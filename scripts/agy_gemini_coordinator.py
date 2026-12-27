#!/usr/bin/env python3
"""協調 Pantheon 私密 run、sanitized outbox 與使用者擁有的 Gemini runner。"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from scripts import agy_content_publisher as publisher
from scripts import agy_create_redraft as create_redraft
from scripts import agy_editorial_contracts as editorial_contracts
from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from scripts import pantheon_content_runtime_manifest as formal_runtime
from scripts.pantheon_locales import MATRIX_LOCALES, TRANSLATION_LOCALES
from scripts.agy_gemini_outbox import (
    ExternalJobFailed,
    ExternalJobPending,
    MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES,
    OUTBOX_MAX_TRANSPORT_RETRIES,
    SHA256_PATTERN,
    atomic_write_json,
    build_external_request,
    build_external_replacement_request,
    classify_external_failure,
    consume_external_response,
    failed_external_replacement_decision_path,
    read_closed_json_artifact,
    run_pipeline_tick,
    validate_external_failure_receipt,
    validate_external_request,
)
from scripts.agy_gemini_runner import process_once, published_translation_source_loader


MAX_BRIEF_BYTES = 12 * 1024
MAX_ACTIVE_RUNS_PER_CYCLE = 5
DEFAULT_NEW_MATRIX_MIN_ACTIVE_RUNS = 2
DEFAULT_NEW_MATRIX_MAX_NEW_RUNS_PER_CYCLE = 1
DEFAULT_NEW_MATRIX_MAX_ARTICLES_PER_RUN = 5
DEFAULT_LEGACY_MAX_NEW_RUNS_PER_CYCLE = 1
MAX_LEGACY_REWRITE_LINEAGE_RETRIES = 100
CONTENT_LANES = ("new", "rewrite", "i18n-new", "i18n-rewrite")
ROUTING_SCHEMA_VERSION = 1
RUN_IDENTITY_SCHEMA_VERSION = 1
OPERATOR_TERMINALIZATION_REASONS = frozenset({
    "SUPERSEDED_REQUEST_SCHEMA_ABORT",
    "UNSUPPORTED_MODEL_CANARY_ABORT",
})
DANGLING_ACTIVE_TERMINALIZATION_REASONS = frozenset({
    "UNRECOVERABLE_RUN_DIR_MISSING",
})
STALE_SUCCEEDED_WRITER_TERMINALIZATION_REASONS = frozenset({
    "CURRENT_ACCEPTANCE_REQUIRES_FRESH_WRITER",
})
FAILED_REPLACEMENT_RESUME_PREFLIGHT_REASONS = frozenset({
    "NO_ANTIGRAVITY_LOW_MODEL_LABEL",
})
FAILED_REPLACEMENT_NO_ERROR_CODE_SENTINEL = "NO_ERROR_CODE"
LEGACY_NULL_CORRELATION_PREFIX = "legacy-null-correlation:"
JOB_ID_PATTERN = re.compile(r"^[0-9a-f]{40}$")
EXACT_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
Tick = Callable[[Path, Path], dict[str, Any]]
Process = Callable[[Path], dict[str, str]]
EditorialFactory = Callable[[dict[str, Any]], dict[str, Any]]
EditorialWriter = Callable[[dict[str, Any]], dict[str, Any]]
EditorialReviewer = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
COORDINATOR_RECEIPT_RUN_ID = "ra-slice-002-synthetic-create-run"
COORDINATOR_RECEIPT_ALLOWED_RUNTIME_KEYS = frozenset(
    {
        "status",
        "runtime_identity_digest",
    }
)
COORDINATOR_RECEIPT_CALLER_VERDICT_KEYS = frozenset(
    {
        "valid",
        "ready",
        "verdict",
    }
)


class CoordinatorReceiptBlocked(ValueError):
    """Coordinator create/run receipt preflight 的穩定 fail-closed boundary。"""


def _validate_formal_runtime(
    queue_root: Path,
    actor_root: Path | None = None,
) -> dict[str, Any]:
    return formal_runtime.validate_runtime_tick(
        "com.pantheon.agy-gemini-coordinator",
        queue_root=queue_root.resolve(),
        state_root=Path(
            os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", Path.cwd())
        ),
        actor_root=(actor_root or Path.cwd()).resolve(),
        log_root=Path(os.environ.get("PANTHEON_RUNTIME_LOG_ROOT", Path.cwd())),
    )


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


def _coordinator_receipt_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _coordinator_receipt_evidence_identifier(
    sandbox_root: Path,
    evidence_root: Path,
    artifact_name: str,
) -> str:
    artifact_path = (evidence_root / artifact_name).resolve(strict=False)
    if not artifact_path.is_file():
        raise CoordinatorReceiptBlocked("evidence: artifact must exist")
    try:
        relative = artifact_path.relative_to(sandbox_root)
    except ValueError as error:
        raise CoordinatorReceiptBlocked(
            "evidence: artifact must stay under trusted sandbox root"
        ) from error
    return relative.as_posix()


def _coordinator_receipt_identifier(value: object, label: str, case: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise CoordinatorReceiptBlocked(f"{case}: {label} is required")
    return value


def _coordinator_receipt_blocked_artifact(
    evidence_root: Path | None,
    *,
    case: str,
    step: str,
    entrypoint: str,
    reason: str,
    execution_line_id: str | None = None,
    correlation_id: str | None = None,
    actor_identity: str | None = None,
    runtime_identity_digest: str | None = None,
) -> None:
    if evidence_root is None:
        return
    artifact = {
        "schema_version": 1,
        "case": case,
        "step": step,
        "entrypoint": entrypoint,
        "outcome": "BLOCKED",
        "reason": reason,
        "execution_line_id": execution_line_id or "unavailable",
        "correlation_id": correlation_id or "unavailable",
        "actor_identity": actor_identity or "unavailable",
        "runtime_identity_digest": runtime_identity_digest or "0" * 64,
        "production_mutation": False,
    }
    atomic_write_json(evidence_root / f"blocked-{step}.json", artifact)


def _coordinator_receipt_block(
    evidence_root: Path | None,
    *,
    case: str,
    step: str = "create",
    reason: str,
    execution_line_id: str | None = None,
    correlation_id: str | None = None,
    actor_identity: str | None = None,
    runtime_identity_digest: str | None = None,
) -> None:
    _coordinator_receipt_blocked_artifact(
        evidence_root,
        case=case,
        step=step,
        entrypoint="scripts.agy_gemini_coordinator:coordinator_create_run_receipt_preflight",
        reason=reason,
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
        runtime_identity_digest=runtime_identity_digest,
    )
    raise CoordinatorReceiptBlocked(f"{case}: {reason}")


def _coordinator_receipt_create_blocked_probe(
    *,
    trusted_sandbox_root: Path,
    run_root: Path,
    queue_root: Path,
    evidence_root: Path,
    execution_line_id: str,
    correlation_id: str,
    actor_identity: str,
    runtime_identity_digest: str,
    runtime_receipt: Mapping[str, Any],
) -> None:
    try:
        coordinator_create_run_receipt_preflight(
            trusted_sandbox_root=trusted_sandbox_root,
            run_root=run_root,
            queue_root=queue_root,
            evidence_root=evidence_root,
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_identity_digest,
            runtime_receipt=dict(runtime_receipt),
            brief=None,
            lane="new",
            tick=lambda *_args: {"status": "unreachable"},
            process=lambda *_args, **_kwargs: {"status": "unreachable"},
        )
    except CoordinatorReceiptBlocked:
        artifact_path = evidence_root / "blocked-create.json"
        if artifact_path.is_file():
            artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
            if artifact.get("case") == "missing-brief":
                return
    _coordinator_receipt_block(
        evidence_root,
        case="missing-brief-probe-drift",
        reason="missing brief probe did not reject",
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
        runtime_identity_digest=runtime_identity_digest,
    )


def _coordinator_receipt_run_blocked_probe(
    *,
    queue_root: Path,
    evidence_root: Path,
    repo_root: Path,
    execution_line_id: str,
    correlation_id: str,
    actor_identity: str,
    runtime_identity_digest: str,
) -> None:
    try:
        cycle_once(
            queue_root,
            repo_root=repo_root,
            exact_run_ids=["ra-slice-002-missing-negative-probe"],
        )
    except ValueError as error:
        reason = str(error)
        if reason.startswith("exact run ids not found:"):
            _coordinator_receipt_blocked_artifact(
                evidence_root,
                case="run-boundary",
                step="run",
                entrypoint="scripts.agy_gemini_coordinator:cycle_once",
                reason=reason,
                execution_line_id=execution_line_id,
                correlation_id=correlation_id,
                actor_identity=actor_identity,
                runtime_identity_digest=runtime_identity_digest,
            )
            return
        raise
    _coordinator_receipt_block(
        evidence_root,
        case="run-boundary-probe-drift",
        step="run",
        reason="missing exact run id probe did not reject",
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
        runtime_identity_digest=runtime_identity_digest,
    )


def _coordinator_receipt_sandbox_root(path: Path) -> Path:
    root = Path(path)
    if not root.is_absolute():
        raise CoordinatorReceiptBlocked("sandbox-root: trusted sandbox root must be absolute")
    try:
        resolved = root.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise CoordinatorReceiptBlocked(
            "sandbox-root: trusted sandbox root is invalid"
        ) from error
    if resolved != root or not resolved.is_dir() or root.is_symlink():
        raise CoordinatorReceiptBlocked(
            "sandbox-root: trusted sandbox root must be canonical"
        )
    return resolved


def _coordinator_receipt_descendant(
    sandbox_root: Path,
    path: Path,
    label: str,
) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise CoordinatorReceiptBlocked(f"{label}: root must be absolute")
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise CoordinatorReceiptBlocked(f"{label}: root is invalid") from error
    if resolved == sandbox_root or not resolved.is_relative_to(sandbox_root):
        raise CoordinatorReceiptBlocked(
            f"{label}: root must be a strict trusted sandbox descendant"
        )
    return resolved


def _coordinator_receipt_validate_roots(
    *,
    trusted_sandbox_root: Path,
    run_root: Path,
    queue_root: Path,
    evidence_root: Path,
) -> tuple[Path, Path, Path, Path]:
    sandbox_root = _coordinator_receipt_sandbox_root(trusted_sandbox_root)
    resolved_run = _coordinator_receipt_descendant(sandbox_root, run_root, "run")
    resolved_queue = _coordinator_receipt_descendant(sandbox_root, queue_root, "queue")
    resolved_evidence = _coordinator_receipt_descendant(
        sandbox_root,
        evidence_root,
        "evidence",
    )
    pairs = (
        ("run", resolved_run, "queue", resolved_queue),
        ("run", resolved_run, "evidence", resolved_evidence),
        ("queue", resolved_queue, "evidence", resolved_evidence),
    )
    for left_label, left, right_label, right in pairs:
        if left == right or left.is_relative_to(right) or right.is_relative_to(left):
            raise CoordinatorReceiptBlocked(
                f"{left_label}/{right_label}: roots must not overlap"
            )
    return sandbox_root, resolved_run, resolved_queue, resolved_evidence


def _coordinator_receipt_runtime_digest(
    runtime_identity_digest: object,
    runtime_receipt: object,
    evidence_root: Path,
    *,
    execution_line_id: str,
    correlation_id: str,
    actor_identity: str,
) -> str:
    if not isinstance(runtime_receipt, Mapping):
        _coordinator_receipt_block(
            evidence_root,
            case="runtime-missing-digest",
            reason="runtime identity receipt is required",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
        )
    if COORDINATOR_RECEIPT_CALLER_VERDICT_KEYS.intersection(runtime_receipt):
        _coordinator_receipt_block(
            evidence_root,
            case="caller-verdict",
            reason="caller-supplied verdict is not accepted",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
        )
    if set(runtime_receipt) - COORDINATOR_RECEIPT_ALLOWED_RUNTIME_KEYS:
        _coordinator_receipt_block(
            evidence_root,
            case="extra-runtime-key",
            reason="runtime identity receipt contains unsupported keys",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
        )
    if runtime_receipt.get("status") != "PASS":
        _coordinator_receipt_block(
            evidence_root,
            case="runtime-missing-digest",
            reason="runtime identity receipt must be PASS",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
        )
    digest = runtime_receipt.get("runtime_identity_digest")
    if (
        type(digest) is not str
        or SHA256_PATTERN.fullmatch(digest) is None
        or digest != runtime_identity_digest
    ):
        _coordinator_receipt_block(
            evidence_root,
            case=(
                "runtime-digest-mismatch"
                if type(digest) is str
                and type(runtime_identity_digest) is str
                and SHA256_PATTERN.fullmatch(runtime_identity_digest) is not None
                else "runtime-missing-digest"
            ),
            reason="runtime identity digest is invalid",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=digest if type(digest) is str else None,
        )
    return digest


def _coordinator_receipt_brief(
    brief: object,
    evidence_root: Path,
    *,
    execution_line_id: str,
    correlation_id: str,
    actor_identity: str,
    runtime_identity_digest: str,
) -> dict[str, Any]:
    if not isinstance(brief, Mapping):
        _coordinator_receipt_block(
            evidence_root,
            case="missing-brief",
            reason="brief is required",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_identity_digest,
        )
    articles = brief.get("articles")
    if (
        brief.get("schema_version") != 1
        or brief.get("run_id") != COORDINATOR_RECEIPT_RUN_ID
        or brief.get("mode") != "create"
        or not isinstance(articles, list)
        or len(articles) > 1
    ):
        _coordinator_receipt_block(
            evidence_root,
            case="too-many-articles",
            reason="brief must be the fixed synthetic create brief with at most one article",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_identity_digest,
        )
    return dict(brief)


def _coordinator_receipt_step(
    *,
    capability: str,
    ordinal: int,
    input_digest: str,
    output_digest: str,
    execution_line_id: str,
    correlation_id: str,
    actor_identity: str,
    runtime_identity_digest: str,
    positive_evidence: str,
    negative_evidence: str,
) -> dict[str, Any]:
    return {
        "capability": capability,
        "ordinal": ordinal,
        "entrypoint": "scripts.agy_gemini_coordinator:coordinator_create_run_receipt_preflight",
        "input_digest": input_digest,
        "output_digest": output_digest,
        "execution_line_id": execution_line_id,
        "correlation_id": correlation_id,
        "actor_identity": actor_identity,
        "runtime_identity_digest": runtime_identity_digest,
        "positive_evidence": positive_evidence,
        "negative_evidence": negative_evidence,
        "positive_outcome": "PASS",
        "negative_outcome": "BLOCKED",
    }


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_only_enabled() -> bool:
    raw = os.environ.get("AGY_GEMINI_NEW_ONLY", "0")
    if raw not in {"0", "1"}:
        raise ValueError("AGY_GEMINI_NEW_ONLY must be 0 or 1")
    return raw == "1"


def _brief(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "brief.json"
    if not path.is_file():
        raise ValueError("run directory must contain brief.json")
    brief = multilingual.read_translation_brief_payload(path)
    if brief.get("mode") != "translate_existing" and path.stat().st_size > MAX_BRIEF_BYTES:
        raise ValueError("brief exceeds 12 KB")
    run_id = brief.get("run_id")
    articles = brief.get("articles")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("brief run_id must be non-empty")
    if not isinstance(articles, list) or len(articles) > 5:
        raise ValueError("brief articles must contain at most 5 items")
    return brief


def _validate_mode_lane_pair(mode: object, lane: object) -> tuple[str, str]:
    if type(mode) is not str or type(lane) is not str:
        raise ValueError("invalid active run routing")
    expected_lanes = {
        "create": {"new"},
        "rewrite_existing_body": {"rewrite"},
        "translate_existing": {"i18n-new", "i18n-rewrite"},
    }.get(mode)
    if expected_lanes is None or lane not in expected_lanes:
        raise ValueError("invalid active run routing")
    return mode, lane


def _routing_from_brief(
    brief: dict[str, Any],
    legacy_article_ids: set[str],
) -> tuple[str, str]:
    mode = brief.get("mode")
    if mode == "create":
        return _validate_mode_lane_pair(mode, brief.get("lane", "new"))
    if mode == "rewrite_existing_body":
        return _validate_mode_lane_pair(mode, brief.get("lane", "rewrite"))
    if mode != "translate_existing":
        raise ValueError(f"unsupported active run mode: {mode}")
    articles = brief.get("articles")
    if not isinstance(articles, list) or not articles or not isinstance(articles[0], dict):
        raise ValueError("translation run has no source article")
    lane = brief.get("lane")
    if lane is None:
        source_article_id = str(articles[0].get("source_article_id") or "")
        lane = "i18n-rewrite" if source_article_id in legacy_article_ids else "i18n-new"
    return _validate_mode_lane_pair(mode, lane)


def _identity_article_ids_from_brief(brief: dict[str, Any]) -> list[str]:
    mode = brief.get("mode")
    articles = brief.get("articles")
    if not isinstance(articles, list):
        raise ValueError("run identity articles are invalid")
    article_ids: list[str] = []
    for article in articles:
        if not isinstance(article, dict):
            raise ValueError("run identity article is invalid")
        value: object = None
        if mode == "create":
            target = article.get("target")
            value = target.get("id") if isinstance(target, dict) else article.get("id")
        elif mode == "rewrite_existing_body":
            value = article.get("article_id")
        elif mode == "translate_existing":
            value = article.get("source_article_id")
        if type(value) is not str or not value or value.strip() != value:
            raise ValueError("run identity article id is invalid")
        article_ids.append(value)
    if len(article_ids) != len(set(article_ids)):
        raise ValueError("run identity article ids must be unique")
    return sorted(article_ids)


def _build_identity_envelope(
    mode: str,
    lane: str,
    article_ids: Iterable[str],
) -> dict[str, Any]:
    _validate_mode_lane_pair(mode, lane)
    normalized_ids = sorted(article_ids)
    identity = {
        "schema_version": RUN_IDENTITY_SCHEMA_VERSION,
        "mode": mode,
        "lane": lane,
        "article_ids": normalized_ids,
    }
    encoded = json.dumps(
        identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return {**identity, "digest": hashlib.sha256(encoded).hexdigest()}


def _validate_identity_envelope(value: object) -> dict[str, Any]:
    if type(value) is not dict or set(value) != {
        "schema_version",
        "mode",
        "lane",
        "article_ids",
        "digest",
    }:
        raise ValueError("run identity envelope fields are invalid")
    if value.get("schema_version") != RUN_IDENTITY_SCHEMA_VERSION:
        raise ValueError("run identity envelope schema is invalid")
    mode, lane = _validate_mode_lane_pair(value.get("mode"), value.get("lane"))
    article_ids = value.get("article_ids")
    if (
        not isinstance(article_ids, list)
        or any(type(article_id) is not str or not article_id or article_id.strip() != article_id for article_id in article_ids)
        or article_ids != sorted(set(article_ids))
    ):
        raise ValueError("run identity envelope article ids are invalid")
    expected = _build_identity_envelope(mode, lane, article_ids)
    if value != expected:
        raise ValueError("run identity envelope digest mismatch")
    return expected


def _identity_envelope_from_brief(brief: dict[str, Any]) -> dict[str, Any]:
    if brief.get("mode") == "translate_existing" and brief.get("lane") is None:
        raise ValueError("translate run lane is required for durable identity")
    mode, lane = _routing_from_brief(brief, set())
    return _build_identity_envelope(mode, lane, _identity_article_ids_from_brief(brief))


def _state_path(run_id: str, queue_root: Path) -> Path:
    opaque_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    return queue_root / "runs" / f"{opaque_id}.json"


def _run_identity_lock_path(run_id: str, queue_root: Path) -> Path:
    opaque_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    return queue_root / "run-identity-locks" / f"{opaque_id}.lock"


@contextmanager
def _run_identity_lock(run_id: str, queue_root: Path) -> Iterator[None]:
    path = _run_identity_lock_path(run_id, queue_root.resolve())
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _reservation_is_owned(
    state: object,
    *,
    run_id: str,
    run_dir: Path,
    correlation_id: str,
    reservation_token: str,
) -> bool:
    return (
        isinstance(state, dict)
        and state.get("status") == "reserved"
        and state.get("run_id") == run_id
        and state.get("run_dir") == str(run_dir.resolve())
        and state.get("correlation_id") == correlation_id
        and state.get("reservation_token") == reservation_token
    )


def _reservation_marker_path(path: Path, reservation_token: str, phase: str) -> Path:
    return path.with_name(f".{path.name}.{reservation_token}.{phase}")


def _write_json_exclusive(path: Path, payload: object) -> None:
    try:
        with path.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as error:
        raise ValueError("reservation ownership mismatch") from error


def _reserve_run_identity(
    run_id: str,
    run_dir: Path,
    queue_root: Path,
    correlation_id: str,
    reservation_token: str,
) -> Path:
    path = _state_path(run_id, queue_root.resolve())
    reservation = {
        "schema_version": 1,
        "run_id": run_id,
        "run_dir": str(run_dir.resolve()),
        "status": "reserved",
        "correlation_id": correlation_id,
        "reservation_token": reservation_token,
        "reserved_at": _now(),
    }
    with _run_identity_lock(run_id, queue_root):
        if run_dir.exists():
            raise ValueError("exact run identity is already in use")
        path.parent.mkdir(parents=True, exist_ok=True)
        if any(path.parent.glob(f".{path.name}.*.transition")) or any(
            path.parent.glob(f".{path.name}.*.cleanup")
        ):
            raise ValueError("exact run identity has a stale transaction")
        try:
            _write_json_exclusive(path, reservation)
        except ValueError as error:
            raise ValueError("exact run identity is already in use") from error
    return path


def _release_run_reservation(
    run_id: str,
    run_dir: Path,
    queue_root: Path,
    correlation_id: str,
    reservation_token: str,
) -> None:
    path = _state_path(run_id, queue_root.resolve())
    cleanup_path = _reservation_marker_path(path, reservation_token, "cleanup")
    with _run_identity_lock(run_id, queue_root):
        try:
            os.rename(path, cleanup_path)
        except FileNotFoundError:
            return
        try:
            state = json.loads(cleanup_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            state = None
        if not _reservation_is_owned(
            state,
            run_id=run_id,
            run_dir=run_dir,
            correlation_id=correlation_id,
            reservation_token=reservation_token,
        ):
            if not path.exists():
                os.rename(cleanup_path, path)
            return
        cleanup_path.unlink()


def _activate_run_reservation(
    run_id: str,
    staging_run_dir: Path,
    run_dir: Path,
    queue_root: Path,
    correlation_id: str,
    reservation_token: str,
    *, publisher_state_root: Path | None = None,
    publisher_journal: publisher.MutationJournal | None = None,
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> dict[str, Any]:
    state_path = _state_path(run_id, queue_root.resolve())
    transition_path = _reservation_marker_path(
        state_path,
        reservation_token,
        "transition",
    )
    preflight_brief = _brief(staging_run_dir) if (staging_run_dir / "brief.json").is_file() else {}
    owner_journal, publisher_state_root = _native_owner_journal(preflight_brief, publisher_state_root, publisher_journal)
    if owner_journal is not None:
        _validate_formal_runtime(queue_root)
    policy = publisher.resolve_locale_policy(owner_journal.repo_root if owner_journal else pipeline.CREATE_INPUT_REPO_ROOT,
        daily_total=daily_total, enabled_locales=enabled_locales)
    if policy is not None:
        daily_total, enabled_locales = policy["daily_total"], policy["enabled_locales"]
    if daily_total is not None or enabled_locales is not None:
        if daily_total is None or enabled_locales is None or owner_journal is None:
            raise ValueError("locale quota requires explicit total, locales and pinned create input")
    owner_scope = owner_journal.state_scope(publisher_state_root, blocking=True) if owner_journal else nullcontext()
    with owner_scope:
        if owner_journal is not None:
            owner_journal._acquire_state(blocking=True)
        with _run_identity_lock(run_id, queue_root):
            if owner_journal is not None:
                try:
                    reservation = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as error:
                    raise ValueError("reservation ownership mismatch") from error
                if not _reservation_is_owned(
                    reservation, run_id=run_id, run_dir=run_dir, correlation_id=correlation_id,
                    reservation_token=reservation_token,
                ):
                    raise ValueError("reservation ownership mismatch")
                current_brief = _brief(staging_run_dir)
                if current_brief != preflight_brief:
                    raise ValueError("exact staged create input changed before activation")
                if current_brief.get("run_id") != run_id or staging_run_dir.name != run_id:
                    raise ValueError("exact run identity closure failed")
                pipeline.validate_locale_matrix_brief(owner_journal.repo_root if owner_journal else pipeline.CREATE_INPUT_REPO_ROOT, current_brief)
                if run_dir.exists():
                    raise ValueError("exact run identity is already in use")
                _assert_native_owner_available(owner_journal, queue_root, publisher_state_root, current_brief, daily_total=daily_total, enabled_locales=enabled_locales)
            try:
                os.rename(state_path, transition_path)
            except FileNotFoundError as error:
                raise ValueError("reservation ownership mismatch") from error
            try:
                reservation = json.loads(transition_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                reservation = None
            if not _reservation_is_owned(
                reservation,
                run_id=run_id,
                run_dir=run_dir,
                correlation_id=correlation_id,
                reservation_token=reservation_token,
            ):
                if not state_path.exists():
                    os.rename(transition_path, state_path)
                raise ValueError("reservation ownership mismatch")
            staging_identity = None
            published = False
            active_created = False
            try:
                brief = _brief(staging_run_dir)
                if pipeline.create_input_from_brief(brief) is not None and (owner_journal is None or brief != preflight_brief):
                    raise ValueError("exact staged create input changed before activation")
                if brief.get("run_id") != run_id or staging_run_dir.name != run_id:
                    raise ValueError("exact run identity closure failed")
                identity_envelope = _identity_envelope_from_brief(brief)
                create_input = pipeline.create_input_from_brief(brief)
                if create_input is not None:
                    pipeline.validate_locale_matrix_brief(owner_journal.repo_root if owner_journal else pipeline.CREATE_INPUT_REPO_ROOT, brief)
                if "create_redraft" in brief:
                    create_redraft._validate_reserved_lineage(queue_root, brief)
                if run_dir.exists():
                    raise ValueError("exact run identity is already in use")
                staging_identity = staging_run_dir.stat()
                os.rename(staging_run_dir, run_dir)
                published = True
                _cleanup_staging(staging_run_dir.parent)
                now = _now()
                state = {
                    "schema_version": 1,
                    "run_id": run_id,
                    "run_dir": str(run_dir.resolve()),
                    "status": "active",
                    "correlation_id": correlation_id,
                    "registered_at": now,
                    "updated_at": now,
                    "identity_envelope": identity_envelope,
                }
                state.update(mode=identity_envelope["mode"], lane=identity_envelope["lane"], routing_schema_version=ROUTING_SCHEMA_VERSION)
                if daily_total is not None:
                    state["publication_mode"] = "independent_locales"
                if create_input is not None:
                    state["create_input"] = create_input
                if "create_redraft" in brief:
                    state["create_redraft"] = brief["create_redraft"]
                transition_path.unlink()
                _write_json_exclusive(state_path, state)
                active_created = True
                return state
            except BaseException:
                if published and not active_created and staging_identity is not None:
                    try:
                        published_identity = run_dir.stat()
                    except FileNotFoundError:
                        published_identity = None
                    if (
                        published_identity is not None
                        and published_identity.st_dev == staging_identity.st_dev
                        and published_identity.st_ino == staging_identity.st_ino
                        and not staging_run_dir.exists()
                    ):
                        staging_run_dir.parent.mkdir(parents=True, exist_ok=True)
                        os.rename(run_dir, staging_run_dir)
                if transition_path.exists():
                    transition_path.unlink()
                raise


def _cleanup_staging(staging_token_root: Path) -> None:
    if staging_token_root.exists():
        shutil.rmtree(staging_token_root)
    if staging_token_root.exists():
        raise ValueError("exact run staging cleanup failed")
    staging_root = staging_token_root.parent
    try:
        staging_root.rmdir()
    except OSError:
        pass


def _translation_replacement_decision_path(
    queue_root: Path,
    run_id: str,
) -> Path:
    opaque_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    return queue_root / "translation-replacement-decisions" / f"{opaque_id}.json"



def _native_owner_journal(
    brief: dict[str, Any], publisher_state_root: Path | None,
    publisher_journal: publisher.MutationJournal | None,
) -> tuple[publisher.MutationJournal | None, Path | None]:
    """以明示根／原 journal 薄接既有共同鎖；legacy 未 pin 保留原路徑。"""
    if pipeline.create_input_from_brief(brief) is None:
        return None, publisher_state_root
    if publisher_state_root is None and publisher_journal is not None:
        publisher_state_root = publisher_journal._state_root
    if publisher_state_root is None and os.environ.get("PANTHEON_FORMAL_RUNTIME") == "1":
        publisher_state_root = Path(os.environ["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"])
    if publisher_state_root is None or not publisher_state_root.is_absolute():
        raise ValueError("create input owner admission requires explicit publisher_state_root")
    owner = publisher_journal or publisher.MutationJournal(pipeline.CREATE_INPUT_REPO_ROOT, publisher.run_git)
    return owner, publisher_state_root.resolve()


def _assert_native_owner_available(
    owner: publisher.MutationJournal, queue_root: Path, state_root: Path,
    brief: dict[str, Any], *, exclude_run_ids: frozenset[str] = frozenset(),
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> None:
    """在既有共同邊界內重驗 slot／URL；不改已保存的 target。"""
    for article in brief["articles"]:
        owners = publisher.locale_slot_owners(
            owner.repo_root, queue_root.resolve(), state_root, article["target"]["id"],
            brief["source"]["locale"], target=article["target"], exclude_run_ids=exclude_run_ids,
        )
        if owners:
            raise ValueError("locale slot already has an owner or URL reservation")
    if daily_total is not None:
        if not brief.get("create_redraft") and not pipeline.locale_topic_available(owner.repo_root,
                brief["source"]["locale"], {a["matrix"]["id"] for a in brief["articles"]}):
            raise publisher.LocaleQuotaFull("legacy_topic_completed_or_held")
        try:
            publisher.assert_locale_quota(owner, queue_root.resolve(), state_root,
                [(brief["source"]["locale"], article["target"]["id"]) for article in brief["articles"]],
                daily_total=daily_total, enabled_locales=enabled_locales)
        except publisher.LocaleQuotaFull:
            raise
        except publisher.PublishBlocked as error:
            raise ValueError(str(error)) from error


def register_run(
    run_dir: Path,
    queue_root: Path,
    *,
    correlation_id: str | None = None,
    publisher_state_root: Path | None = None, publisher_journal: publisher.MutationJournal | None = None,
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> dict[str, Any]:
    """將一個本機私密 run 登記為 active；不建立外部 request。"""
    _validate_formal_runtime(queue_root)
    resolved = run_dir.resolve()
    brief = _brief(resolved)
    identity_envelope = _identity_envelope_from_brief(brief)
    if brief.get("mode") == "translate_existing":
        multilingual._normalize_registered_translation_brief(
            brief, resolved, trusted_state={
                "run_id": brief["run_id"], "run_dir": str(resolved),
                "status": "active", "lane": identity_envelope["lane"],
                "identity_envelope": identity_envelope,
            },
        )
    path = _state_path(str(brief["run_id"]), queue_root.resolve())
    owner_journal, publisher_state_root = _native_owner_journal(brief, publisher_state_root, publisher_journal)
    policy = publisher.resolve_locale_policy(owner_journal.repo_root if owner_journal else pipeline.CREATE_INPUT_REPO_ROOT,
        daily_total=daily_total, enabled_locales=enabled_locales)
    if policy is not None:
        daily_total, enabled_locales = policy["daily_total"], policy["enabled_locales"]
    if daily_total is not None or enabled_locales is not None:
        if daily_total is None or enabled_locales is None or owner_journal is None:
            raise ValueError("locale quota requires explicit total, locales and pinned create input")
    owner_scope = owner_journal.state_scope(publisher_state_root, blocking=True) if owner_journal else nullcontext()
    with owner_scope:
        if owner_journal is not None:
            owner_journal._acquire_state(blocking=True)
        with _run_identity_lock(str(brief["run_id"]), queue_root):
            if path.exists():
                state = json.loads(path.read_text(encoding="utf-8"))
                if state.get("run_dir") != str(resolved) or state.get("run_id") != brief["run_id"]:
                    raise ValueError("registered run identity collision")
                if _validate_identity_envelope(state.get("identity_envelope")) != identity_envelope:
                    raise ValueError("registered run identity envelope mismatch")
                pipeline.validate_registered_create_input(state, brief, repo_root=owner_journal.repo_root if owner_journal else None)
                return state
            if owner_journal is not None:
                _assert_native_owner_available(owner_journal, queue_root, publisher_state_root, brief, daily_total=daily_total, enabled_locales=enabled_locales)
            now = _now()
            effective_correlation_id = correlation_id or secrets.token_hex(16)
            if not effective_correlation_id or effective_correlation_id.strip() != effective_correlation_id:
                raise ValueError("correlation id is required")
            state = {
                "schema_version": 1,
                "run_id": brief["run_id"],
                "run_dir": str(resolved),
                "status": "active",
                "correlation_id": effective_correlation_id,
                "registered_at": now,
                "updated_at": now,
                "identity_envelope": identity_envelope,
            }
            mode = str(identity_envelope["mode"])
            lane = str(identity_envelope["lane"])
            state["routing_schema_version"] = ROUTING_SCHEMA_VERSION
            state["mode"] = mode
            state["lane"] = lane
            create_input = pipeline.create_input_from_brief(brief)
            if create_input is not None:
                pipeline.validate_locale_matrix_brief(owner_journal.repo_root if owner_journal else pipeline.CREATE_INPUT_REPO_ROOT, brief)
                state["create_input"] = create_input
            if "create_redraft" in brief:
                state["create_redraft"] = brief["create_redraft"]
            if daily_total is not None:
                state["publication_mode"] = "independent_locales"
            atomic_write_json(path, state)
            return state


def read_run_state(run_dir: Path, queue_root: Path) -> dict[str, Any]:
    _validate_formal_runtime(queue_root)
    brief = _brief(run_dir.resolve())
    path = _state_path(str(brief["run_id"]), queue_root.resolve())
    if not path.exists():
        raise ValueError("run is not registered")
    return json.loads(path.read_text(encoding="utf-8"))


def _read_run_state_by_id(run_id: str, queue_root: Path) -> dict[str, Any]:
    _validate_formal_runtime(queue_root)
    if EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise ValueError("run id format is invalid")
    path = _state_path(run_id, queue_root.resolve())
    if not path.exists():
        raise ValueError("run is not registered")
    state = json.loads(path.read_text(encoding="utf-8"))
    if type(state) is not dict or state.get("run_id") != run_id:
        raise ValueError("registered run identity mismatch")
    return state


def coordinator_create_run_receipt_preflight(
    *,
    trusted_sandbox_root: Path,
    run_root: Path,
    queue_root: Path,
    evidence_root: Path,
    execution_line_id: str,
    correlation_id: str,
    actor_identity: str,
    runtime_identity_digest: str,
    runtime_receipt: dict[str, Any] | None,
    brief: Mapping[str, Any] | None,
    lane: str = "new",
    tick: Tick | None = None,
    process: Callable[..., dict[str, str]] | None = None,
) -> dict[str, Any]:
    """在 trusted sandbox 內產生 coordinator create/run normalized receipt。"""

    try:
        (
            sandbox_root,
            resolved_run_root,
            resolved_queue_root,
            resolved_evidence_root,
        ) = _coordinator_receipt_validate_roots(
            trusted_sandbox_root=trusted_sandbox_root,
            run_root=run_root,
            queue_root=queue_root,
            evidence_root=evidence_root,
        )
    except CoordinatorReceiptBlocked:
        raise

    execution_line_id = _coordinator_receipt_identifier(
        execution_line_id,
        "execution_line_id",
        "execution-line",
    )
    if type(correlation_id) is not str or not correlation_id or correlation_id.strip() != correlation_id:
        _coordinator_receipt_block(
            resolved_evidence_root,
            case="blank-correlation",
            reason="correlation_id is required",
            execution_line_id=execution_line_id,
            correlation_id=None if type(correlation_id) is not str else correlation_id,
        )
    actor_identity = _coordinator_receipt_identifier(
        actor_identity,
        "actor_identity",
        "actor",
    )
    if lane != "new":
        _coordinator_receipt_block(
            resolved_evidence_root,
            case="wrong-lane",
            reason="lane must be the fixed synthetic new lane",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_identity_digest,
        )
    runtime_digest = _coordinator_receipt_runtime_digest(
        runtime_identity_digest,
        runtime_receipt,
        resolved_evidence_root,
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
    )
    synthetic_brief = _coordinator_receipt_brief(
        brief,
        resolved_evidence_root,
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
        runtime_identity_digest=runtime_digest,
    )
    run_id = str(synthetic_brief["run_id"])
    run_dir = resolved_run_root / run_id
    create_input_digest = _coordinator_receipt_digest(
        {
            "brief": synthetic_brief,
            "execution_line_id": execution_line_id,
            "correlation_id": correlation_id,
            "actor_identity": actor_identity,
            "runtime_identity_digest": runtime_digest,
        }
    )
    atomic_write_json(run_dir / "brief.json", synthetic_brief)
    registered = register_run(
        run_dir,
        resolved_queue_root,
        correlation_id=correlation_id,
    )
    if (
        registered.get("run_id") != run_id
        or registered.get("run_dir") != str(run_dir.resolve())
        or registered.get("correlation_id") != correlation_id
    ):
        _coordinator_receipt_block(
            resolved_evidence_root,
            case="create-identity-drift",
            reason="registered run identity drifted",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_digest,
        )
    create_state_projection = {
        "schema_version": registered.get("schema_version"),
        "run_id": registered.get("run_id"),
        "run_dir_digest": _coordinator_receipt_digest(
            {"root": "run", "run_id": run_id}
        ),
        "status": registered.get("status"),
        "correlation_id": registered.get("correlation_id"),
    }
    create_output_digest = _coordinator_receipt_digest(create_state_projection)
    create_positive = {
        "schema_version": 1,
        "step": "create",
        "entrypoint": "scripts.agy_gemini_coordinator:register_run",
        "outcome": "PASS",
        "execution_line_id": execution_line_id,
        "correlation_id": correlation_id,
        "actor_identity": actor_identity,
        "runtime_identity_digest": runtime_digest,
        "input_digest": create_input_digest,
        "output_digest": create_output_digest,
        "run_id": run_id,
        "state_digest": create_output_digest,
        "production_mutation": False,
    }
    atomic_write_json(resolved_evidence_root / "positive-create.json", create_positive)
    _coordinator_receipt_create_blocked_probe(
        trusted_sandbox_root=sandbox_root,
        run_root=resolved_run_root,
        queue_root=resolved_queue_root,
        evidence_root=resolved_evidence_root,
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
        runtime_identity_digest=runtime_digest,
        runtime_receipt=runtime_receipt,
    )

    tick_calls = 0

    def local_tick(local_run_dir: Path, job_queue_root: Path) -> dict[str, object]:
        nonlocal tick_calls
        tick_calls += 1
        if tick_calls == 1:
            raise ExternalJobPending("ra-slice-002-local-job")
        return {
            "status": "complete",
            "bounded": True,
            "job_queue": job_queue_root.name,
            "run_id": local_run_dir.name,
        }

    def local_process(
        _queue_root: Path,
        **_kwargs: object,
    ) -> dict[str, str]:
        return {"status": "processed", "job_id": "ra-slice-002-local-job"}

    try:
        summary = cycle_once(
            resolved_queue_root,
            tick=tick or local_tick,
            process=process or local_process,
            repo_root=resolved_run_root.parent,
            exact_run_ids=[run_id],
        )
    except ValueError as error:
        reason = str(error)
        if not reason.startswith("exact run ids not found:"):
            raise
        _coordinator_receipt_block(
            resolved_evidence_root,
            case="run-boundary",
            step="run",
            reason=f"coordinator run boundary rejected: {reason}",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_digest,
        )
    final_state = read_run_state(run_dir, resolved_queue_root)
    if final_state.get("correlation_id") != correlation_id:
        _coordinator_receipt_block(
            resolved_evidence_root,
            case="correlation-drift",
            step="run",
            reason="correlation drifted across create/run",
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_digest,
        )
    run_projection = {
        "summary": summary,
        "state": {
            "run_id": final_state.get("run_id"),
            "run_dir_digest": _coordinator_receipt_digest(
                {"root": "run", "run_id": run_id}
            ),
            "status": final_state.get("status"),
            "correlation_id": final_state.get("correlation_id"),
            "result": final_state.get("result"),
        },
    }
    run_output_digest = _coordinator_receipt_digest(run_projection)
    run_positive = {
        "schema_version": 1,
        "step": "run",
        "entrypoint": "scripts.agy_gemini_coordinator:cycle_once",
        "outcome": "PASS",
        "execution_line_id": execution_line_id,
        "correlation_id": correlation_id,
        "actor_identity": actor_identity,
        "runtime_identity_digest": runtime_digest,
        "input_digest": create_output_digest,
        "output_digest": run_output_digest,
        "run_id": run_id,
        "summary_digest": _coordinator_receipt_digest(summary),
        "state_digest": _coordinator_receipt_digest(run_projection["state"]),
        "production_mutation": False,
    }
    atomic_write_json(resolved_evidence_root / "positive-run.json", run_positive)
    _coordinator_receipt_run_blocked_probe(
        queue_root=resolved_queue_root,
        evidence_root=resolved_evidence_root,
        repo_root=resolved_run_root.parent,
        execution_line_id=execution_line_id,
        correlation_id=correlation_id,
        actor_identity=actor_identity,
        runtime_identity_digest=runtime_digest,
    )
    negative_matrix = {
        "schema_version": 1,
        "execution_line_id": execution_line_id,
        "correlation_id": correlation_id,
        "actor_identity": actor_identity,
        "runtime_identity_digest": runtime_digest,
        "production_mutation": False,
        "blocked_cases": [
            "missing-brief",
            "blank-correlation",
            "wrong-lane",
            "untrusted-root",
            "runtime-missing-digest",
            "runtime-digest-mismatch",
            "caller-verdict",
            "extra-runtime-key",
        ],
    }
    atomic_write_json(resolved_evidence_root / "negative-matrix.json", negative_matrix)
    receipt_steps = [
        _coordinator_receipt_step(
            capability="create",
            ordinal=1,
            input_digest=create_input_digest,
            output_digest=create_output_digest,
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_digest,
            positive_evidence=_coordinator_receipt_evidence_identifier(
                sandbox_root,
                resolved_evidence_root,
                "positive-create.json",
            ),
            negative_evidence=_coordinator_receipt_evidence_identifier(
                sandbox_root,
                resolved_evidence_root,
                "blocked-create.json",
            ),
        ),
        _coordinator_receipt_step(
            capability="run",
            ordinal=2,
            input_digest=create_output_digest,
            output_digest=run_output_digest,
            execution_line_id=execution_line_id,
            correlation_id=correlation_id,
            actor_identity=actor_identity,
            runtime_identity_digest=runtime_digest,
            positive_evidence=_coordinator_receipt_evidence_identifier(
                sandbox_root,
                resolved_evidence_root,
                "positive-run.json",
            ),
            negative_evidence=_coordinator_receipt_evidence_identifier(
                sandbox_root,
                resolved_evidence_root,
                "blocked-run.json",
            ),
        ),
    ]
    return {
        "schema_version": 1,
        "mode": "synthetic-non-production",
        "execution_line_id": execution_line_id,
        "correlation_id": correlation_id,
        "actor_identity": actor_identity,
        "runtime_identity_digest": runtime_digest,
        "canary_created": False,
        "production_mutation": False,
        "created_run_id": run_id,
        "receipt_steps": receipt_steps,
        "run_summary": summary,
    }


def terminalize_pending_job(
    run_dir: Path,
    queue_root: Path,
    *,
    job_queue_root: Path | None = None,
    lane: str,
    expected_run_id: str,
    job_id: str,
    request_sha256: str,
    model: str,
    role: str,
    transport_attempt: int,
    reason: str,
    execute: bool = False,
) -> dict[str, Any]:
    """預覽或終止一筆 identity 完全相符、仍未被 runner claim 的 outbox job。"""
    if JOB_ID_PATTERN.fullmatch(job_id) is None:
        raise ValueError("operator terminalization job id is invalid")
    if SHA256_PATTERN.fullmatch(request_sha256) is None:
        raise ValueError("operator terminalization request hash is invalid")
    if role not in {"writer", "reviewer"}:
        raise ValueError("operator terminalization role is invalid")
    if (
        type(transport_attempt) is not int
        or type(transport_attempt) is bool
        or not 0 <= transport_attempt <= OUTBOX_MAX_TRANSPORT_RETRIES
    ):
        raise ValueError("operator terminalization transport attempt is invalid")
    if reason not in OPERATOR_TERMINALIZATION_REASONS:
        raise ValueError("operator terminalization reason is not closed")

    if lane not in CONTENT_LANES:
        raise ValueError("operator terminalization lane is invalid")
    state_root = queue_root.resolve()
    job_root = (job_queue_root or state_root).resolve()
    if job_root != state_root and (
        job_root.parent != state_root / "lanes" or job_root.name != lane
    ):
        raise ValueError("operator terminalization job queue root does not match lane")
    resolved_run_dir = run_dir.resolve()
    brief = _brief(resolved_run_dir)
    if brief.get("run_id") != expected_run_id:
        raise ValueError("operator terminalization run id mismatch")
    state = read_run_state(resolved_run_dir, state_root)
    if (
        state.get("run_id") != expected_run_id
        or state.get("run_dir") != str(resolved_run_dir)
    ):
        raise ValueError("operator terminalization state identity mismatch")
    expected_identity = {
        "job_id": job_id,
        "request_sha256": request_sha256,
        "model": model,
        "role": role,
        "transport_attempt": transport_attempt,
    }
    decision_path = job_root / "operator-terminalizations" / f"{job_id}.json"
    state_receipt = {
        "decision": str(decision_path.relative_to(state_root)),
        **expected_identity,
        "lane": lane,
        "reason": reason,
    }
    operator_state_matches = (
        state.get("status") == "failed"
        and state.get("error_type") == "OperatorTerminalized"
        and state.get("last_job_id") == job_id
        and state.get("operator_terminalization") == state_receipt
    )

    outbox_path = job_root / "outbox" / f"{job_id}.json"
    claimed_path = job_root / "outbox" / f"{job_id}.json.terminalizing"
    processing_path = job_root / "processing" / f"{job_id}.json"
    archive_path = job_root / "archive" / f"{job_id}.json"
    resolved_paths = [
        ("outbox", outbox_path),
        ("terminalizing", claimed_path),
        ("processing", processing_path),
        ("archive", archive_path),
    ]
    locations = [(name, path) for name, path in resolved_paths if path.exists()]
    if len(locations) != 1:
        raise ValueError("operator terminalization request location is ambiguous")
    location, request_path = locations[0]
    if location == "processing":
        raise ValueError("operator terminalization job is already processing")
    if request_path.is_symlink() or not request_path.is_file():
        raise ValueError("operator terminalization requires regular request file")
    if (job_root / "inbox" / f"{job_id}.json").exists() or (
        job_root / "failed" / f"{job_id}.json"
    ).exists():
        raise ValueError("operator terminalization job already has a provider outcome")
    if (job_root / "production-attempts" / f"{job_id}.attempt").exists():
        raise ValueError("operator terminalization job already has production attempt evidence")

    request_bytes = request_path.read_bytes()
    request = json.loads(request_bytes)
    validate_external_request(request)
    actual_identity = {
        "job_id": request.get("job_id"),
        "request_sha256": request.get("request_sha256"),
        "model": request.get("model"),
        "role": request.get("role"),
        "transport_attempt": request.get("transport_attempt", 0),
    }
    if actual_identity != expected_identity:
        raise ValueError("operator terminalization request identity mismatch")
    request_file_sha256 = hashlib.sha256(request_bytes).hexdigest()

    decision: dict[str, Any] | None = None
    if decision_path.exists():
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
        required_decision = {
            "schema_version",
            "status",
            "action",
            "run_id",
            "lane",
            "job_id",
            "request_sha256",
            "model",
            "role",
            "transport_attempt",
            "reason",
            "request_file_sha256",
            "claimed_at",
            "from",
            "to",
        }
        allowed_decision = required_decision | {"terminalized_at"}
        if (
            type(decision) is not dict
            or not required_decision <= set(decision)
            or not set(decision) <= allowed_decision
            or decision.get("schema_version") != 1
            or decision.get("status") not in {"terminalizing", "terminalized"}
            or (decision.get("status") == "terminalized")
            != ("terminalized_at" in decision)
            or decision.get("action") != "terminalize_pending"
            or decision.get("run_id") != expected_run_id
            or decision.get("lane") != lane
            or any(decision.get(key) != value for key, value in expected_identity.items())
            or decision.get("reason") != reason
            or decision.get("request_file_sha256") != request_file_sha256
            or decision.get("from") != "outbox"
            or decision.get("to") != "archive"
        ):
            raise ValueError("operator terminalization decision identity mismatch")
        try:
            datetime.fromisoformat(str(decision["claimed_at"]))
            if "terminalized_at" in decision:
                datetime.fromisoformat(str(decision["terminalized_at"]))
        except ValueError:
            raise ValueError("operator terminalization decision timestamp is invalid") from None

    result = {
        "status": "dry_run",
        "action": "terminalize_pending",
        "run_id": expected_run_id,
        "lane": lane,
        **expected_identity,
        "reason": reason,
        "from": "outbox",
        "to": "archive",
    }
    if operator_state_matches:
        if location != "archive" or decision is None:
            raise ValueError("operator terminalization terminal state evidence is incomplete")
        if decision["status"] == "terminalized":
            return {
                **result,
                "status": "already_terminalized",
                "from": "archive",
                "decision": state_receipt["decision"],
            }
        if not execute:
            return {**result, "from": "archive"}
        decision = {**decision, "status": "terminalized", "terminalized_at": _now()}
        atomic_write_json(decision_path, decision)
        return {
            **result,
            "status": "terminalized",
            "from": "archive",
            "decision": state_receipt["decision"],
        }
    if state.get("status") != "active":
        raise ValueError("operator terminalization requires active run")
    if state.get("last_job_id") != job_id:
        raise ValueError("operator terminalization last job mismatch")
    if decision is not None and location == "outbox":
        raise ValueError("operator terminalization decision conflicts with pending outbox")
    if location == "archive" and decision is None:
        raise ValueError("operator terminalization archive lacks operator decision")
    if not execute:
        return {**result, "from": location}

    if location == "outbox":
        try:
            os.replace(outbox_path, claimed_path)
        except FileNotFoundError:
            if processing_path.exists():
                raise ValueError("operator terminalization job is already processing") from None
            raise ValueError("operator terminalization lost atomic claim") from None
        request_path = claimed_path
        location = "terminalizing"
    if decision is None:
        decision = {
            "schema_version": 1,
            "status": "terminalizing",
            "action": "terminalize_pending",
            "run_id": expected_run_id,
            "lane": lane,
            **expected_identity,
            "reason": reason,
            "request_file_sha256": request_file_sha256,
            "claimed_at": _now(),
            "from": "outbox",
            "to": "archive",
        }
        atomic_write_json(decision_path, decision)
    if location == "terminalizing":
        if archive_path.exists():
            raise ValueError("operator terminalization archive target already exists")
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(request_path, archive_path)

    state["status"] = "failed"
    state["last_job_id"] = job_id
    state["error_type"] = "OperatorTerminalized"
    state["operator_terminalization"] = state_receipt
    state.pop("error_code", None)
    state.pop("failure_category", None)
    state.pop("transport_attempts", None)
    state.pop("result", None)
    _write_state(state_root, state)
    if decision["status"] != "terminalized":
        decision = {**decision, "status": "terminalized", "terminalized_at": _now()}
        atomic_write_json(decision_path, decision)
    return {
        **result,
        "status": "terminalized",
        "decision": state_receipt["decision"],
    }


def _stale_succeeded_writer_receipt_path(queue_root: Path, job_id: str) -> Path:
    if JOB_ID_PATTERN.fullmatch(job_id) is None:
        raise ValueError("stale succeeded writer terminalization job id is invalid")
    return queue_root / "succeeded-provider-terminalizations" / f"{job_id}.json"


def _read_stale_succeeded_writer_artifact(
    path: Path,
    *,
    expected_digest: str,
    label: str,
) -> tuple[dict[str, Any], bytes]:
    if path.is_symlink() or not path.is_file() or path.parent.is_symlink():
        raise ValueError(f"{label} must be a regular file below a regular directory")
    encoded = path.read_bytes()
    if hashlib.sha256(encoded).hexdigest() != expected_digest:
        raise ValueError(f"{label} digest mismatch")
    try:
        payload = json.loads(encoded)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} JSON is invalid") from error
    if type(payload) is not dict:
        raise ValueError(f"{label} JSON must be an object")
    return payload, encoded


def terminalize_stale_succeeded_writer(
    run_dir: Path,
    queue_root: Path,
    *,
    job_queue_root: Path,
    lane: str,
    expected_run_id: str,
    expected_job_id: str,
    expected_request_sha256: str,
    expected_prompt_sha256: str,
    expected_schema_sha256: str,
    expected_result_sha256: str,
    expected_registry_digest: str,
    expected_writer_operation_digest: str,
    expected_attempt_digest: str,
    expected_inbox_digest: str,
    expected_archive_digest: str,
    reason: str,
    execute: bool = False,
) -> dict[str, Any]:
    """以 exact hashes 終結單一已成功但未消費的 new Writer outcome。"""
    if lane != "new":
        raise ValueError("stale succeeded writer terminalization requires new lane")
    if EXACT_RUN_ID_PATTERN.fullmatch(expected_run_id) is None:
        raise ValueError("stale succeeded writer terminalization run id is invalid")
    if JOB_ID_PATTERN.fullmatch(expected_job_id) is None:
        raise ValueError("stale succeeded writer terminalization job id is invalid")
    expected_hashes = {
        "request_sha256": expected_request_sha256,
        "prompt_sha256": expected_prompt_sha256,
        "schema_sha256": expected_schema_sha256,
        "result_sha256": expected_result_sha256,
        "registry_digest": expected_registry_digest,
        "writer_operation_digest": expected_writer_operation_digest,
        "attempt_digest": expected_attempt_digest,
        "inbox_digest": expected_inbox_digest,
        "archive_digest": expected_archive_digest,
    }
    if any(SHA256_PATTERN.fullmatch(value) is None for value in expected_hashes.values()):
        raise ValueError("stale succeeded writer terminalization hash is invalid")
    if reason not in STALE_SUCCEEDED_WRITER_TERMINALIZATION_REASONS:
        raise ValueError("stale succeeded writer terminalization reason is invalid")
    if queue_root.is_symlink() or not queue_root.is_dir():
        raise ValueError("stale succeeded writer terminalization queue root is invalid")
    state_root = queue_root.resolve(strict=True)
    if job_queue_root.is_symlink() or not job_queue_root.is_dir():
        raise ValueError("stale succeeded writer terminalization job root is invalid")
    job_root = job_queue_root.resolve(strict=True)
    if job_root != state_root / "lanes" / "new":
        raise ValueError("stale succeeded writer terminalization job root is not new lane")
    if not run_dir.is_absolute() or run_dir.is_symlink():
        raise ValueError("stale succeeded writer terminalization run directory is invalid")
    resolved_run_dir = run_dir.resolve(strict=True)
    if resolved_run_dir != run_dir or not resolved_run_dir.is_dir():
        raise ValueError("stale succeeded writer terminalization run directory is not canonical")

    brief_path = resolved_run_dir / "brief.json"
    if brief_path.is_symlink() or not brief_path.is_file():
        raise ValueError("stale succeeded writer terminalization brief is invalid")
    brief = _brief(resolved_run_dir)
    if brief.get("run_id") != expected_run_id or brief.get("mode") != "create":
        raise ValueError("stale succeeded writer terminalization brief identity mismatch")

    attempt_dir = resolved_run_dir / "attempts" / "01"
    writer_path = attempt_dir / "writer-operation.json"
    candidate_paths = (
        resolved_run_dir / "candidate.json",
        resolved_run_dir / "review.json",
        resolved_run_dir / "review.md",
        attempt_dir / "candidate.json",
        attempt_dir / "external-candidate.json",
        attempt_dir / "review.json",
        attempt_dir / "external-review.json",
    )
    if any(path.exists() or path.is_symlink() for path in candidate_paths):
        raise ValueError("stale succeeded writer terminalization crossed candidate or review boundary")
    attempts_root = resolved_run_dir / "attempts"
    if (
        attempts_root.is_symlink()
        or not attempts_root.is_dir()
        or [path.name for path in sorted(attempts_root.iterdir())] != ["01"]
    ):
        raise ValueError("stale succeeded writer terminalization has a second writer attempt")

    archive_path = job_root / "archive" / f"{expected_job_id}.json"
    inbox_path = job_root / "inbox" / f"{expected_job_id}.json"
    attempt_path = job_root / "production-attempts" / f"{expected_job_id}.attempt"
    forbidden_job_paths = (
        job_root / "outbox" / f"{expected_job_id}.json",
        job_root / "outbox" / f"{expected_job_id}.json.terminalizing",
        job_root / "processing" / f"{expected_job_id}.json",
        job_root / "failed" / f"{expected_job_id}.json",
    )
    if any(path.exists() or path.is_symlink() for path in forbidden_job_paths):
        raise ValueError("stale succeeded writer terminalization job location is ambiguous")

    receipt_path = _stale_succeeded_writer_receipt_path(state_root, expected_job_id)
    receipt_relative = str(receipt_path.relative_to(state_root))
    state_marker = {
        "receipt": receipt_relative,
        "lane": lane,
        "run_id": expected_run_id,
        "job_id": expected_job_id,
        "reason": reason,
        **expected_hashes,
    }
    result = {
        "status": "READY_TO_EXECUTE",
        "action": "terminalize_stale_succeeded_writer",
        "lane": lane,
        "run_id": expected_run_id,
        "job_id": expected_job_id,
        "reason": reason,
        "receipt": receipt_relative,
        "provider_calls": 0,
        "reviewer_calls": 0,
        "publisher_calls": 0,
    }

    with _dangling_active_terminalization_lock(state_root):
        writer, _writer_bytes = _read_stale_succeeded_writer_artifact(
            writer_path,
            expected_digest=expected_writer_operation_digest,
            label="stale succeeded writer operation",
        )
        archive, archive_bytes = _read_stale_succeeded_writer_artifact(
            archive_path,
            expected_digest=expected_archive_digest,
            label="stale succeeded writer archive",
        )
        inbox, inbox_bytes = _read_stale_succeeded_writer_artifact(
            inbox_path,
            expected_digest=expected_inbox_digest,
            label="stale succeeded writer inbox",
        )
        attempt, attempt_bytes = _read_stale_succeeded_writer_artifact(
            attempt_path,
            expected_digest=expected_attempt_digest,
            label="stale succeeded writer attempt",
        )
        validate_external_request(archive)
        actual_result_sha256 = _coordinator_receipt_digest(inbox.get("result"))
        if (
            archive.get("job_id") != expected_job_id
            or archive.get("request_sha256") != expected_request_sha256
            or archive.get("prompt_sha256") != expected_prompt_sha256
            or archive.get("schema_sha256") != expected_schema_sha256
            or archive.get("role") != "writer"
            or writer.get("role") != "writer"
            or writer.get("model") != archive.get("model")
            or writer.get("status") != "pending"
            or writer.get("error_type") != "ExternalJobPending"
            or writer.get("prompt_sha256") != expected_prompt_sha256
            or writer.get("schema_sha256") != expected_schema_sha256
            or attempt != {
                "schema_version": 1,
                "job_id": expected_job_id,
                "request_sha256": expected_request_sha256,
                "attempt_status": "succeeded",
            }
            or inbox.get("schema_version") != 1
            or inbox.get("job_id") != expected_job_id
            or inbox.get("request_sha256") != expected_request_sha256
            or inbox.get("model") != archive.get("model")
            or actual_result_sha256 != expected_result_sha256
        ):
            raise ValueError("stale succeeded writer terminalization identity mismatch")

        state_path = _state_path(expected_run_id, state_root)
        if state_path.is_symlink() or not state_path.is_file():
            raise ValueError("stale succeeded writer terminalization registry is invalid")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if type(state) is not dict:
            raise ValueError("stale succeeded writer terminalization registry is invalid")
        existing_receipt: dict[str, Any] | None = None
        if receipt_path.exists() or receipt_path.is_symlink():
            existing_receipt = read_closed_json_artifact(
                receipt_path,
                max_bytes=256 * 1024,
                label="stale succeeded writer terminalization receipt",
            )
            required = {
                "schema_version", "status", "action", "terminalized_at", "identity",
                "before_digest", "after_digest", "before", "after", "protected_sha256",
            }
            allowed = required | {"finalized_at"}
            if (
                set(existing_receipt) not in (required, allowed)
                or existing_receipt.get("schema_version") != 1
                or existing_receipt.get("status") not in {"PREPARED", "TERMINALIZED"}
                or (existing_receipt.get("status") == "TERMINALIZED")
                != ("finalized_at" in existing_receipt)
                or existing_receipt.get("action") != "terminalize_stale_succeeded_writer"
                or existing_receipt.get("identity") != state_marker
                or existing_receipt.get("before_digest") != expected_registry_digest
                or existing_receipt.get("protected_sha256") != {
                    "archive": expected_archive_digest,
                    "inbox": expected_inbox_digest,
                    "attempt": expected_attempt_digest,
                    "writer_operation": expected_writer_operation_digest,
                }
                or type(existing_receipt.get("before")) is not dict
                or type(existing_receipt.get("after")) is not dict
                or _canonical_json_file_sha256(existing_receipt["before"])
                != expected_registry_digest
                or _canonical_json_file_sha256(existing_receipt["after"])
                != existing_receipt.get("after_digest")
            ):
                raise ValueError("stale succeeded writer terminalization receipt identity mismatch")
            before_state = existing_receipt["before"]
            after_state = existing_receipt["after"]
            current_digest = _canonical_json_file_sha256(state)
            if current_digest == existing_receipt["after_digest"] and state == after_state:
                if existing_receipt["status"] == "TERMINALIZED":
                    return {**result, "status": "already_terminalized", "after_digest": current_digest}
                if not execute:
                    return {**result, "status": "READY_TO_EXECUTE", "recovery": "FINALIZE_RECEIPT"}
            elif current_digest == expected_registry_digest and state == before_state:
                if existing_receipt["status"] != "PREPARED":
                    raise ValueError("stale succeeded writer terminalization state regressed")
            else:
                raise ValueError("stale succeeded writer terminalization state differs from receipt")
        else:
            before_state = state
            if _canonical_json_file_sha256(before_state) != expected_registry_digest:
                raise ValueError("stale succeeded writer terminalization registry digest mismatch")
            if (
                before_state.get("status") != "active"
                or before_state.get("run_id") != expected_run_id
                or before_state.get("run_dir") != str(resolved_run_dir)
                or before_state.get("last_job_id") != expected_job_id
                or before_state.get("mode") != "create"
                or before_state.get("lane") != "new"
                or "result" in before_state
            ):
                raise ValueError("stale succeeded writer terminalization registry identity mismatch")
            identity = _validate_identity_envelope(before_state.get("identity_envelope"))
            if identity.get("mode") != "create" or identity.get("lane") != "new":
                raise ValueError("stale succeeded writer terminalization envelope is not new lane")
            terminalized_at = _now()
            after_state = dict(before_state)
            after_state["status"] = "failed"
            after_state["error_type"] = "SucceededProviderOutcomeTerminalized"
            after_state["succeeded_provider_terminalization"] = state_marker
            after_state["terminalized_at"] = terminalized_at
            after_state["updated_at"] = terminalized_at
            after_state.pop("error_code", None)
            after_state.pop("failure_category", None)
            after_state.pop("transport_attempts", None)
            after_state.pop("result", None)
            existing_receipt = {
                "schema_version": 1,
                "status": "PREPARED",
                "action": "terminalize_stale_succeeded_writer",
                "terminalized_at": terminalized_at,
                "identity": state_marker,
                "before_digest": expected_registry_digest,
                "after_digest": _canonical_json_file_sha256(after_state),
                "before": before_state,
                "after": after_state,
                "protected_sha256": {
                    "archive": expected_archive_digest,
                    "inbox": expected_inbox_digest,
                    "attempt": expected_attempt_digest,
                    "writer_operation": expected_writer_operation_digest,
                },
            }
        if not execute:
            return result

        if not receipt_path.exists():
            if _canonical_json_file_sha256(_read_run_state_by_id(expected_run_id, state_root)) != expected_registry_digest:
                raise ValueError("stale succeeded writer terminalization registry changed before receipt")
            atomic_write_json(receipt_path, existing_receipt)
        current = _read_run_state_by_id(expected_run_id, state_root)
        if current == existing_receipt["before"]:
            atomic_write_json(state_path, existing_receipt["after"])
        elif current != existing_receipt["after"]:
            raise ValueError("stale succeeded writer terminalization registry changed after receipt")
        if (
            hashlib.sha256(archive_path.read_bytes()).hexdigest() != expected_archive_digest
            or hashlib.sha256(inbox_path.read_bytes()).hexdigest() != expected_inbox_digest
            or hashlib.sha256(attempt_path.read_bytes()).hexdigest() != expected_attempt_digest
            or hashlib.sha256(writer_path.read_bytes()).hexdigest()
            != expected_writer_operation_digest
            or archive_path.read_bytes() != archive_bytes
            or inbox_path.read_bytes() != inbox_bytes
            or attempt_path.read_bytes() != attempt_bytes
        ):
            raise ValueError("stale succeeded writer terminalization protected evidence changed")
        if existing_receipt["status"] != "TERMINALIZED":
            existing_receipt = {
                **existing_receipt,
                "status": "TERMINALIZED",
                "finalized_at": _now(),
            }
            atomic_write_json(receipt_path, existing_receipt)
        return {
            **result,
            "status": "terminalized",
            "after_digest": existing_receipt["after_digest"],
        }


def _failed_external_replacement_lock_path(queue_root: Path, source_job_id: str) -> Path:
    if JOB_ID_PATTERN.fullmatch(source_job_id) is None:
        raise ValueError("failed external replacement source job id is invalid")
    return queue_root


@contextmanager
def _failed_external_replacement_lock(queue_root: Path, source_job_id: str) -> Iterator[None]:
    path = _failed_external_replacement_lock_path(queue_root.resolve(), source_job_id)
    if not path.is_dir():
        raise ValueError("failed external replacement queue root is unavailable")
    descriptor = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _canonical_json_file_sha256(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    return hashlib.sha256(encoded).hexdigest()


def _dangling_active_terminalization_path(queue_root: Path, run_id: str) -> Path:
    if EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise ValueError("dangling active terminalization run id is invalid")
    return queue_root / "dangling-active-terminalizations" / f"{run_id}.json"


@contextmanager
def _dangling_active_terminalization_lock(queue_root: Path) -> Iterator[None]:
    if not queue_root.is_dir():
        raise ValueError("dangling active terminalization queue root is unavailable")
    descriptor = os.open(queue_root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _canonical_missing_run_dir(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError("dangling active run directory must be absolute")
    canonical = path.resolve(strict=False)
    if path != canonical:
        raise ValueError("dangling active run directory must be canonical")
    if path.exists() or path.is_symlink():
        raise ValueError("dangling active run directory is not missing")
    return canonical


def read_dangling_active_terminalization(
    queue_root: Path,
    *,
    expected_run_id: str,
    expected_registry_digest: str,
    expected_run_dir: Path,
    reason: str,
) -> dict[str, Any]:
    """只讀既有終態 fact；不授予 mutation 權限，也不建立鎖或收據。"""
    if EXACT_RUN_ID_PATTERN.fullmatch(expected_run_id) is None:
        raise ValueError("dangling active terminalization run id is invalid")
    if SHA256_PATTERN.fullmatch(expected_registry_digest) is None:
        raise ValueError("dangling active terminalization registry digest is invalid")
    if reason not in DANGLING_ACTIVE_TERMINALIZATION_REASONS:
        raise ValueError("dangling active terminalization reason is invalid")

    root = queue_root.resolve()
    run_dir = _canonical_missing_run_dir(expected_run_dir)
    state_path = _state_path(expected_run_id, root)
    receipt_path = _dangling_active_terminalization_path(root, expected_run_id)
    receipt_relative = str(receipt_path.relative_to(root))
    result = {
        "status": "dry_run",
        "action": "terminalize_dangling_active",
        "run_id": expected_run_id,
        "run_dir": str(run_dir),
        "reason": reason,
        "receipt": receipt_relative,
    }

    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise ValueError("dangling active terminalization receipt is missing")
    if state_path.is_symlink() or not state_path.is_file():
        raise ValueError("dangling active terminalization registry is missing")
    receipt_raw = receipt_path.read_bytes()
    receipt = json.loads(receipt_raw)
    if (
        type(receipt) is not dict
        or receipt.get("schema_version") != 1
        or receipt.get("status") != "terminalized"
        or receipt.get("action") != "terminalize_dangling_active"
        or receipt.get("run_id") != expected_run_id
        or receipt.get("run_dir") != str(run_dir)
        or receipt.get("reason") != reason
        or receipt.get("before_digest") != expected_registry_digest
        or SHA256_PATTERN.fullmatch(str(receipt.get("after_digest") or "")) is None
    ):
        raise ValueError("dangling active terminalization receipt identity mismatch")
    state_raw = state_path.read_bytes()
    state = json.loads(state_raw)
    if type(state) is not dict or state.get("run_id") != expected_run_id:
        raise ValueError("registered run identity mismatch")
    if (
        state.get("status") == "failed"
        and state.get("run_id") == expected_run_id
        and state.get("run_dir") == str(run_dir)
        and state.get("error_type") == "DanglingActiveRunTerminalized"
        and state.get("dangling_active_terminalization") == {
            "receipt": receipt_relative,
            "reason": reason,
            "before_digest": expected_registry_digest,
        }
        and _canonical_json_file_sha256(state) == receipt["after_digest"]
        and receipt.get("after") == state
    ):
        if state_path.read_bytes() != state_raw or receipt_path.read_bytes() != receipt_raw:
            raise ValueError("dangling active terminalization evidence changed during read")
        _canonical_missing_run_dir(expected_run_dir)
        return {
            **result,
            "status": "already_terminalized",
            "before_digest": expected_registry_digest,
            "after_digest": receipt["after_digest"],
        }
    raise ValueError("dangling active terminalization evidence is incomplete")


def terminalize_dangling_active_run(
    queue_root: Path,
    *,
    expected_run_id: str,
    expected_registry_digest: str,
    expected_run_dir: Path,
    reason: str,
    execute: bool = False,
) -> dict[str, Any]:
    """以 CAS 將實體遺失的 active registry 轉成 terminal failed。"""
    if EXACT_RUN_ID_PATTERN.fullmatch(expected_run_id) is None:
        raise ValueError("dangling active terminalization run id is invalid")
    if SHA256_PATTERN.fullmatch(expected_registry_digest) is None:
        raise ValueError("dangling active terminalization registry digest is invalid")
    if reason not in DANGLING_ACTIVE_TERMINALIZATION_REASONS:
        raise ValueError("dangling active terminalization reason is invalid")

    root = queue_root.resolve()
    run_dir = _canonical_missing_run_dir(expected_run_dir)
    state_path = _state_path(expected_run_id, root)
    receipt_path = _dangling_active_terminalization_path(root, expected_run_id)
    receipt_relative = str(receipt_path.relative_to(root))
    result = {
        "status": "dry_run",
        "action": "terminalize_dangling_active",
        "run_id": expected_run_id,
        "run_dir": str(run_dir),
        "reason": reason,
        "receipt": receipt_relative,
    }

    _validate_formal_runtime(root)
    with _dangling_active_terminalization_lock(root):
        if receipt_path.exists():
            return read_dangling_active_terminalization(
                root, expected_run_id=expected_run_id,
                expected_registry_digest=expected_registry_digest,
                expected_run_dir=expected_run_dir, reason=reason,
            )

        if state_path.is_symlink() or not state_path.is_file():
            raise ValueError("dangling active terminalization registry is missing")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if type(state) is not dict:
            raise ValueError("dangling active terminalization registry is invalid")
        before_digest = _canonical_json_file_sha256(state)
        if before_digest != expected_registry_digest:
            raise ValueError("dangling active terminalization registry digest mismatch")
        if state.get("status") != "active":
            raise ValueError("dangling active terminalization requires active run")
        if state.get("run_id") != expected_run_id or state.get("run_dir") != str(run_dir):
            raise ValueError("dangling active terminalization identity mismatch")
        if state.get("identity_envelope") is not None:
            _validate_identity_envelope(state["identity_envelope"])
        if run_dir.exists() or run_dir.is_symlink():
            raise ValueError("dangling active run directory is not missing")
        if not execute:
            return {**result, "before_digest": before_digest}

        terminalized_at = _now()
        after_state = dict(state)
        after_state["status"] = "failed"
        after_state["error_type"] = "DanglingActiveRunTerminalized"
        after_state["dangling_active_terminalization"] = {
            "receipt": receipt_relative,
            "reason": reason,
            "before_digest": before_digest,
        }
        after_state["terminalized_at"] = terminalized_at
        after_state.pop("error_code", None)
        after_state.pop("failure_category", None)
        after_state.pop("transport_attempts", None)
        after_state.pop("result", None)
        _write_state(root, after_state)
        persisted = _read_run_state_by_id(expected_run_id, root)
        after_digest = _canonical_json_file_sha256(persisted)
        if persisted != after_state or after_digest != _canonical_json_file_sha256(after_state):
            raise ValueError("dangling active registry changed during terminalization")

        receipt = {
            "schema_version": 1,
            "status": "terminalized",
            "action": "terminalize_dangling_active",
            "run_id": expected_run_id,
            "run_dir": str(run_dir),
            "reason": reason,
            "before_digest": before_digest,
            "after_digest": after_digest,
            "before": state,
            "after": persisted,
            "terminalized_at": terminalized_at,
        }
        atomic_write_json(receipt_path, receipt)
        try:
            final_state = _read_run_state_by_id(expected_run_id, root)
        except Exception:
            receipt_path.unlink(missing_ok=True)
            raise
        if final_state != persisted or _canonical_json_file_sha256(final_state) != after_digest:
            receipt_path.unlink(missing_ok=True)
            raise ValueError("dangling active registry changed during terminalization")
        return {
            **result,
            "status": "terminalized",
            "before_digest": before_digest,
            "after_digest": after_digest,
        }


def _known_request_locations(queue_root: Path, job_id: str) -> list[tuple[str, Path]]:
    return [
        (name, path)
        for name, path in (
            ("outbox", queue_root / "outbox" / f"{job_id}.json"),
            ("terminalizing", queue_root / "outbox" / f"{job_id}.json.terminalizing"),
            ("processing", queue_root / "processing" / f"{job_id}.json"),
            ("archive", queue_root / "archive" / f"{job_id}.json"),
        )
        if path.exists()
    ]


def _failed_replacement_staging_path(
    queue_root: Path,
    source_job_id: str,
    replacement_job_id: str,
) -> Path:
    if JOB_ID_PATTERN.fullmatch(source_job_id) is None or JOB_ID_PATTERN.fullmatch(replacement_job_id) is None:
        raise ValueError("failed external replacement staging identity is invalid")
    return (
        queue_root
        / "failed-external-job-replacements"
        / f"{source_job_id}.{replacement_job_id}.request-staged.json"
    )


def _failed_replacement_stable_identity(
    decision: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        key: decision.get(key)
        for key in (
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
            "from",
            "to",
        )
    }


def _failed_replacement_resume_artifact_path(
    queue_root: Path,
    source_job_id: str,
    replacement_job_id: str,
) -> Path:
    if JOB_ID_PATTERN.fullmatch(source_job_id) is None or JOB_ID_PATTERN.fullmatch(replacement_job_id) is None:
        raise ValueError("failed external replacement resume identity is invalid")
    return (
        queue_root
        / "failed-external-job-replacements"
        / f"{source_job_id}.{replacement_job_id}.failed-preserved.json"
    )


def _closed_failed_replacement_resume_preflight(
    replacement_request: Mapping[str, Any],
    *,
    local_preflight_reason: str,
) -> str:
    reason = local_preflight_reason
    if reason not in FAILED_REPLACEMENT_RESUME_PREFLIGHT_REASONS:
        raise ValueError("failed external replacement resume preflight reason is invalid")
    model = replacement_request.get("model")
    if reason != "NO_ANTIGRAVITY_LOW_MODEL_LABEL" or type(model) is not str or model in pipeline.ANTIGRAVITY_MODEL_LABELS:
        raise ValueError("failed external replacement resume preflight proof is invalid")
    return f"no Antigravity Low model label for {model}"


def _legacy_null_correlation_requested(
    correlation_id: str,
    *,
    expected_run_id: str,
) -> bool:
    return correlation_id == f"{LEGACY_NULL_CORRELATION_PREFIX}{expected_run_id}"


def _provider_attempt_zero_invalid_receipt(
    job_root: Path,
    source_job_id: str,
    source_request: Mapping[str, Any],
    failure: Mapping[str, Any],
) -> bool:
    return (
        failure.get("error_type") == "ValueError"
        and classify_external_failure(failure) == "INVALID_RECEIPT"
        and "error_code" not in failure
        and "credential_pool" not in failure
        and source_request.get("transport_attempt", 0) == 0
        and not (job_root / "production-attempts" / f"{source_job_id}.attempt").exists()
    )


def _pending_writer_lite_retry_lineage_id(
    source_request: Mapping[str, Any],
    *,
    authority_digest: str,
    target_model: str,
) -> str:
    return hashlib.sha256(
        (
            f"{source_request['job_id']}:{source_request['request_sha256']}:"
            f"{authority_digest}:pending_writer_lite_retry:{target_model}"
        ).encode("ascii")
    ).hexdigest()


def replace_failed_external_job(
    run_dir: Path,
    queue_root: Path,
    *,
    job_queue_root: Path | None = None,
    lane: str,
    expected_run_id: str,
    source_job_id: str,
    request_sha256: str,
    namespace: str,
    correlation_id: str,
    failure_category: str | None = None,
    error_code: str | None = None,
    authority_digest: str,
    pending_writer_lite_retry: bool = False,
    resume_replacement: bool = False,
    local_preflight_reason: str | None = None,
    execute: bool = False,
    plan_only: bool = False,
) -> dict[str, Any]:
    """明確 authority 下，為 terminal failed external job 建立一次性 replacement。"""
    if execute and plan_only:
        raise ValueError("failed external replacement cannot both execute and plan-only")
    if JOB_ID_PATTERN.fullmatch(source_job_id) is None:
        raise ValueError("failed external replacement source job id is invalid")
    if SHA256_PATTERN.fullmatch(request_sha256) is None:
        raise ValueError("failed external replacement request hash is invalid")
    if SHA256_PATTERN.fullmatch(authority_digest) is None:
        raise ValueError("failed external replacement authority digest is invalid")
    if lane not in CONTENT_LANES:
        raise ValueError("failed external replacement lane is invalid")
    if not namespace or namespace.strip() != namespace or re.fullmatch(r"[A-Za-z0-9_-]{1,80}", namespace) is None:
        raise ValueError("failed external replacement namespace is invalid")
    if not correlation_id or correlation_id.strip() != correlation_id:
        raise ValueError("failed external replacement correlation id is invalid")
    if pending_writer_lite_retry and (failure_category is not None or error_code is not None):
        raise ValueError("pending writer lite retry must not use failure identity")
    if not pending_writer_lite_retry:
        if not failure_category or failure_category.strip() != failure_category:
            raise ValueError("failed external replacement failure category is invalid")
        if not error_code or error_code.strip() != error_code:
            raise ValueError("failed external replacement error code is invalid")
    if resume_replacement != (local_preflight_reason is not None):
        raise ValueError("failed external replacement resume requires closed local reason")
    if pending_writer_lite_retry and resume_replacement:
        raise ValueError("pending writer lite retry cannot resume failed replacement")

    state_root = queue_root.resolve()
    job_root = (job_queue_root or state_root).resolve()
    if job_root != state_root and (
        job_root.parent != state_root / "lanes" or job_root.name != lane
    ):
        raise ValueError("failed external replacement job queue root does not match lane")
    resolved_run_dir = run_dir.resolve(strict=False)
    brief_path = resolved_run_dir / "brief.json"
    if brief_path.exists():
        brief = _brief(resolved_run_dir)
        if brief.get("run_id") != expected_run_id:
            raise ValueError("failed external replacement run id mismatch")

    with _failed_external_replacement_lock(job_root, source_job_id):
        state = _read_run_state_by_id(expected_run_id, state_root)
        legacy_null_correlation = (
            state.get("correlation_id") is None
            and _legacy_null_correlation_requested(
                correlation_id,
                expected_run_id=expected_run_id,
            )
        )
        if (
            state.get("run_id") != expected_run_id
            or state.get("run_dir") != str(resolved_run_dir)
            or (
                not legacy_null_correlation
                and state.get("correlation_id") != correlation_id
            )
        ):
            raise ValueError("failed external replacement state identity mismatch")
        if state.get("status") != "active" and not (
            resume_replacement and state.get("status") == "failed"
        ):
            raise ValueError("failed external replacement requires active run")
        if "result" in state:
            raise ValueError("failed external replacement rejects existing success result")
        identity_envelope = _validate_identity_envelope(state.get("identity_envelope"))

        if pending_writer_lite_retry:
            route_config = pipeline.model_route_config_from_environment()
            target_model = route_config.routes["writer"][0]
            if target_model != pipeline.OFFICIAL_LITE_API_MODEL_ROUTES["writer"]:
                raise ValueError("pending writer lite retry requires Lite writer route")
            source_outbox_path = job_root / "outbox" / f"{source_job_id}.json"
            source_archive_path = job_root / "archive" / f"{source_job_id}.json"
            if (
                (job_root / "processing" / f"{source_job_id}.json").exists()
                or (job_root / "outbox" / f"{source_job_id}.json.terminalizing").exists()
            ):
                raise ValueError("pending writer lite retry rejects claimed source job")
            if (job_root / "inbox" / f"{source_job_id}.json").exists() or (
                job_root / "failed" / f"{source_job_id}.json"
            ).exists():
                raise ValueError("pending writer lite retry rejects source provider outcome")
            if (job_root / "production-attempts" / f"{source_job_id}.attempt").exists():
                raise ValueError("pending writer lite retry rejects production attempt evidence")

            decision_path = failed_external_replacement_decision_path(job_root, source_job_id)
            source_locations = _known_request_locations(job_root, source_job_id)
            if decision_path.exists():
                if source_locations != [("archive", source_archive_path)]:
                    raise ValueError("pending writer lite retry source archive identity mismatch")
            elif source_locations != [("outbox", source_outbox_path)]:
                raise ValueError("pending writer lite retry requires pending outbox source")
            source_request_path = source_archive_path if decision_path.exists() else source_outbox_path
            source_request = read_closed_json_artifact(
                source_request_path,
                max_bytes=512 * 1024,
                label="pending writer lite retry source request",
            )
            validate_external_request(source_request)
            if (
                source_request.get("job_id") != source_job_id
                or source_request.get("request_sha256") != request_sha256
                or source_request.get("namespace") != namespace
                or source_request.get("role") != "writer"
            ):
                raise ValueError("pending writer lite retry request identity mismatch")
            if source_request.get("model") == target_model:
                raise ValueError("pending writer lite retry source already uses Lite")
            if not decision_path.exists() and state.get("last_job_id") != source_job_id:
                raise ValueError("pending writer lite retry last job mismatch")

            replacement_request = build_external_request(
                namespace=namespace,
                role="writer",
                model=target_model,
                prompt=str(source_request["prompt"]),
                response_schema=source_request["response_schema"],
            )
            replacement_job_id = str(replacement_request["job_id"])
            replacement_lineage_id = _pending_writer_lite_retry_lineage_id(
                source_request,
                authority_digest=authority_digest,
                target_model=target_model,
            )
            replacement_request_sha256 = _canonical_json_file_sha256(replacement_request)
            decision_relative = str(decision_path.relative_to(state_root))
            identity_receipt_path = (
                state_root / "identity-replacement-receipts" / f"{source_job_id}.json"
            )
            identity_receipt_relative = str(identity_receipt_path.relative_to(state_root))
            identity_receipt = {
                "schema_version": 1,
                "run_id": expected_run_id,
                "source_job_id": source_job_id,
                "request_sha256": request_sha256,
                "decision": decision_relative,
                "identity_envelope": identity_envelope,
            }
            state_receipt = {
                "decision": decision_relative,
                "source_job_id": source_job_id,
                "replacement_job_id": replacement_job_id,
                "request_sha256": request_sha256,
                "namespace": namespace,
                "lane": lane,
                "correlation_id": state.get("correlation_id"),
                "authority_digest": authority_digest,
                "replacement_lineage_id": replacement_lineage_id,
            }
            stable_decision = {
                "schema_version": 1,
                "status": "replacement_created",
                "action": "pending_writer_lite_retry",
                "run_id": expected_run_id,
                "lane": lane,
                "correlation_id": state.get("correlation_id"),
                "namespace": namespace,
                "source_job_id": source_job_id,
                "replacement_job_id": replacement_job_id,
                "request_sha256": request_sha256,
                "model": target_model,
                "role": "writer",
                "source_transport_attempt": source_request.get("transport_attempt", 0),
                "authority_digest": authority_digest,
                "replacement_lineage_id": replacement_lineage_id,
                "request_file_sha256": replacement_request_sha256,
                "from": "outbox",
                "to": "archive+outbox",
            }
            result = {
                "status": "plan_only",
                "action": "pending_writer_lite_retry",
                "run_id": expected_run_id,
                "lane": lane,
                "correlation_id": state.get("correlation_id"),
                "namespace": namespace,
                "source_job_id": source_job_id,
                "replacement_job_id": replacement_job_id,
                "request_sha256": request_sha256,
                "source_model": source_request["model"],
                "model": target_model,
                "role": "writer",
                "source_transport_attempt": source_request.get("transport_attempt", 0),
                "authority_digest": authority_digest,
                "replacement_lineage_id": replacement_lineage_id,
                "from": "outbox",
                "to": "archive+outbox",
            }
            outbox_path = job_root / "outbox" / f"{replacement_job_id}.json"
            staging_path = _failed_replacement_staging_path(
                job_root,
                source_job_id,
                replacement_job_id,
            )

            def validate_staged_request() -> None:
                staged = read_closed_json_artifact(
                    staging_path,
                    max_bytes=512 * 1024,
                    label="pending writer lite retry staged request",
                )
                validate_external_request(staged)
                if staged != replacement_request:
                    raise ValueError("pending writer lite retry staged request identity mismatch")

            def persist_identity_receipt() -> None:
                if identity_receipt_path.exists():
                    existing = json.loads(identity_receipt_path.read_text(encoding="utf-8"))
                    if existing != identity_receipt:
                        raise ValueError("pending writer lite retry identity receipt mismatch")
                    return
                atomic_write_json(identity_receipt_path, identity_receipt)

            def archive_source() -> None:
                if source_archive_path.exists():
                    archived = read_closed_json_artifact(
                        source_archive_path,
                        max_bytes=512 * 1024,
                        label="pending writer lite retry archived source",
                    )
                    validate_external_request(archived)
                    if archived != source_request:
                        raise ValueError("pending writer lite retry archived source mismatch")
                    return
                if not source_outbox_path.exists():
                    raise ValueError("pending writer lite retry source disappeared")
                source_archive_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source_outbox_path, source_archive_path)

            def publish_replacement() -> None:
                locations = _known_request_locations(job_root, replacement_job_id)
                if locations:
                    if locations != [("outbox", outbox_path)]:
                        raise ValueError("pending writer lite retry request location is not publishable")
                    existing = read_closed_json_artifact(
                        outbox_path,
                        max_bytes=512 * 1024,
                        label="pending writer lite retry published request",
                    )
                    validate_external_request(existing)
                    if existing != replacement_request:
                        raise ValueError("pending writer lite retry published request identity mismatch")
                    return
                validate_staged_request()
                outbox_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging_path, outbox_path)

            if decision_path.exists():
                existing_decision = json.loads(decision_path.read_text(encoding="utf-8"))
                if (
                    type(existing_decision) is not dict
                    or _failed_replacement_stable_identity(existing_decision) != stable_decision
                ):
                    raise ValueError("pending writer lite retry decision identity mismatch")
                locations = _known_request_locations(job_root, replacement_job_id)
                if len(locations) > 1:
                    raise ValueError("pending writer lite retry request location is ambiguous")
                if state.get("last_job_id") == source_job_id and state.get("failed_external_job_replacement") is None:
                    validate_staged_request()
                    archive_source()
                    persist_identity_receipt()
                    state["status"] = "active"
                    state["last_job_id"] = replacement_job_id
                    state["failed_external_job_replacement"] = state_receipt
                    state["identity_replacement_receipt"] = identity_receipt_relative
                    state.pop("error_type", None)
                    state.pop("error_code", None)
                    state.pop("failure_category", None)
                    state.pop("transport_attempts", None)
                    state.pop("result", None)
                    _write_state(state_root, state)
                    publish_replacement()
                    return {**result, "status": "replacement_created", "decision": decision_relative}
                if state.get("last_job_id") != replacement_job_id or state.get("failed_external_job_replacement") != state_receipt:
                    raise ValueError("pending writer lite retry evidence is incomplete")
                publish_replacement()
                return {**result, "status": "already_replaced", "decision": decision_relative}

            if state.get("last_job_id") != source_job_id:
                raise ValueError("pending writer lite retry last job mismatch")
            if _known_request_locations(job_root, replacement_job_id):
                raise ValueError("pending writer lite retry request already exists without decision")
            if (job_root / "inbox" / f"{replacement_job_id}.json").exists() or (
                job_root / "failed" / f"{replacement_job_id}.json"
            ).exists():
                raise ValueError("pending writer lite retry already has provider outcome")
            if not execute:
                return result

            decision = {**stable_decision, "created_at": _now()}
            atomic_write_json(staging_path, replacement_request)
            validate_staged_request()
            if hashlib.sha256(staging_path.read_bytes()).hexdigest() != replacement_request_sha256:
                raise ValueError("pending writer lite retry request write drift")
            atomic_write_json(decision_path, decision)
            archive_source()
            persist_identity_receipt()
            state["status"] = "active"
            state["last_job_id"] = replacement_job_id
            state["failed_external_job_replacement"] = state_receipt
            state["identity_replacement_receipt"] = identity_receipt_relative
            state.pop("error_type", None)
            state.pop("error_code", None)
            state.pop("failure_category", None)
            state.pop("transport_attempts", None)
            state.pop("result", None)
            _write_state(state_root, state)
            publish_replacement()
            return {**result, "status": "replacement_created", "decision": decision_relative}

        source_archive_path = job_root / "archive" / f"{source_job_id}.json"
        if (
            not source_archive_path.is_file()
            or source_archive_path.is_symlink()
            or (job_root / "inbox" / f"{source_job_id}.json").exists()
        ):
            raise ValueError("failed external replacement source outcome evidence is invalid")
        if _known_request_locations(job_root, source_job_id) != [("archive", source_archive_path)]:
            raise ValueError("failed external replacement source archive identity is ambiguous")

        source_request = read_closed_json_artifact(
            source_archive_path,
            max_bytes=512 * 1024,
            label="failed external replacement source request",
        )
        validate_external_request(source_request)
        if (
            source_request.get("job_id") != source_job_id
            or source_request.get("request_sha256") != request_sha256
            or source_request.get("namespace") != namespace
        ):
            raise ValueError("failed external replacement request identity mismatch")
        failure = validate_external_failure_receipt(job_root, source_request)
        actual_failure_category = classify_external_failure(failure)
        provider_attempt_zero_invalid_receipt = (
            failure_category == "INVALID_RECEIPT"
            and error_code == FAILED_REPLACEMENT_NO_ERROR_CODE_SENTINEL
            and actual_failure_category == "INVALID_RECEIPT"
            and legacy_null_correlation
            and _provider_attempt_zero_invalid_receipt(
                job_root,
                source_job_id,
                source_request,
                failure,
            )
        )
        if not provider_attempt_zero_invalid_receipt and (
            actual_failure_category != failure_category
            or failure.get("error_code") != error_code
        ):
            raise ValueError("failed external replacement failure identity mismatch")

        replacement_request = build_external_replacement_request(
            source_request,
            authority_digest=authority_digest,
        )
        replacement_job_id = str(replacement_request["job_id"])
        replacement_lineage = replacement_request["replacement"]
        replacement_request_sha256 = _canonical_json_file_sha256(replacement_request)
        decision_path = failed_external_replacement_decision_path(job_root, source_job_id)
        decision_relative = str(decision_path.relative_to(state_root))
        identity_receipt_path = (
            state_root / "identity-replacement-receipts" / f"{source_job_id}.json"
        )
        identity_receipt_relative = str(identity_receipt_path.relative_to(state_root))
        identity_receipt = {
            "schema_version": 1,
            "run_id": expected_run_id,
            "source_job_id": source_job_id,
            "request_sha256": request_sha256,
            "decision": decision_relative,
            "identity_envelope": identity_envelope,
        }
        receipt_correlation_id = (
            state.get("correlation_id") if legacy_null_correlation else correlation_id
        )
        state_receipt = {
            "decision": decision_relative,
            "source_job_id": source_job_id,
            "replacement_job_id": replacement_job_id,
            "request_sha256": request_sha256,
            "namespace": namespace,
            "lane": lane,
            "correlation_id": receipt_correlation_id,
            "authority_digest": authority_digest,
            "replacement_lineage_id": replacement_lineage["lineage_id"],
        }
        stable_decision = {
            "schema_version": 1,
            "status": "replacement_created",
            "action": "replace_failed_external_job",
            "run_id": expected_run_id,
            "lane": lane,
            "correlation_id": receipt_correlation_id,
            "namespace": namespace,
            "source_job_id": source_job_id,
            "replacement_job_id": replacement_job_id,
            "request_sha256": request_sha256,
            "model": source_request["model"],
            "role": source_request["role"],
            "source_transport_attempt": source_request.get("transport_attempt", 0),
            "authority_digest": authority_digest,
            "replacement_lineage_id": replacement_lineage["lineage_id"],
            "request_file_sha256": replacement_request_sha256,
            "from": "archive+failed",
            "to": "outbox",
        }
        result = {
            "status": "plan_only",
            "action": "replace_failed_external_job",
            "run_id": expected_run_id,
            "lane": lane,
            "correlation_id": receipt_correlation_id,
            "namespace": namespace,
            "source_job_id": source_job_id,
            "replacement_job_id": replacement_job_id,
            "request_sha256": request_sha256,
            "model": source_request["model"],
            "role": source_request["role"],
            "source_transport_attempt": source_request.get("transport_attempt", 0),
            "failure_category": actual_failure_category,
            "error_code": failure.get("error_code"),
            "authority_digest": authority_digest,
            "replacement_lineage_id": replacement_lineage["lineage_id"],
            "from": "archive+failed",
            "to": "outbox",
        }
        if provider_attempt_zero_invalid_receipt:
            result["legacy_null_correlation"] = True
            result["operator_correlation_authority"] = correlation_id
            result["source_provider_attempt"] = 0

        outbox_path = job_root / "outbox" / f"{replacement_job_id}.json"
        staging_path = _failed_replacement_staging_path(
            job_root,
            source_job_id,
            replacement_job_id,
        )

        def validate_staged_request() -> None:
            staged = read_closed_json_artifact(
                staging_path,
                max_bytes=512 * 1024,
                label="failed external replacement staged request",
            )
            validate_external_request(staged)
            if staged != replacement_request:
                raise ValueError("failed external replacement staged request identity mismatch")

        def persist_identity_receipt() -> None:
            if identity_receipt_path.exists():
                existing = json.loads(identity_receipt_path.read_text(encoding="utf-8"))
                if existing != identity_receipt:
                    raise ValueError("failed external replacement identity receipt mismatch")
                return
            atomic_write_json(identity_receipt_path, identity_receipt)

        def publish_replacement() -> None:
            locations = _known_request_locations(job_root, replacement_job_id)
            if locations:
                if locations != [("outbox", outbox_path)]:
                    raise ValueError("failed external replacement request location is not publishable")
                existing = read_closed_json_artifact(
                    outbox_path,
                    max_bytes=512 * 1024,
                    label="failed external replacement published request",
                )
                validate_external_request(existing)
                if existing != replacement_request:
                    raise ValueError("failed external replacement published request identity mismatch")
                return
            validate_staged_request()
            outbox_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging_path, outbox_path)

        existing_decision: dict[str, Any] | None = None
        if decision_path.exists():
            existing_decision = json.loads(decision_path.read_text(encoding="utf-8"))
            if (
                type(existing_decision) is not dict
                or _failed_replacement_stable_identity(existing_decision) != stable_decision
            ):
                raise ValueError("failed external replacement decision identity mismatch")
            locations = _known_request_locations(job_root, replacement_job_id)
            if len(locations) > 1:
                raise ValueError("failed external replacement request location is ambiguous")
            if state.get("last_job_id") == source_job_id and state.get("failed_external_job_replacement") is None:
                if locations:
                    raise ValueError("failed external replacement request published before state")
                validate_staged_request()
                persist_identity_receipt()
                state["status"] = "active"
                state["last_job_id"] = replacement_job_id
                state["failed_external_job_replacement"] = state_receipt
                state["identity_replacement_receipt"] = identity_receipt_relative
                state.pop("error_type", None)
                state.pop("error_code", None)
                state.pop("failure_category", None)
                state.pop("transport_attempts", None)
                state.pop("result", None)
                _write_state(state_root, state)
                publish_replacement()
                return {**result, "status": "replacement_created", "decision": decision_relative}
            if state.get("last_job_id") != replacement_job_id or state.get("failed_external_job_replacement") != state_receipt:
                raise ValueError("failed external replacement evidence is incomplete")
            if resume_replacement and locations == [("archive", job_root / "archive" / f"{replacement_job_id}.json")]:
                archived_replacement = read_closed_json_artifact(
                    job_root / "archive" / f"{replacement_job_id}.json",
                    max_bytes=512 * 1024,
                    label="failed external replacement archived request",
                )
                validate_external_request(archived_replacement)
                if archived_replacement != replacement_request:
                    raise ValueError("failed external replacement resume request identity mismatch")
                failed_path = job_root / "failed" / f"{replacement_job_id}.json"
                preserved_failure = _failed_replacement_resume_artifact_path(
                    job_root,
                    source_job_id,
                    replacement_job_id,
                )
                replacement_failure = (
                    validate_external_failure_receipt(job_root, replacement_request)
                    if failed_path.exists()
                    else read_closed_json_artifact(
                        preserved_failure,
                        max_bytes=64 * 1024,
                        label="failed external replacement preserved failure",
                    )
                )
                if (
                    replacement_failure.get("error_type") != "ValueError"
                    or classify_external_failure(replacement_failure) != "INVALID_RECEIPT"
                    or replacement_failure.get("job_id") != replacement_job_id
                    or replacement_failure.get("request_sha256") != request_sha256
                    or (job_root / "production-attempts" / f"{replacement_job_id}.attempt").exists()
                ):
                    raise ValueError("failed external replacement resume evidence mismatch")
                local_preflight = _closed_failed_replacement_resume_preflight(
                    replacement_request,
                    local_preflight_reason=str(local_preflight_reason),
                )
                resume_result = {
                    **result,
                    "status": "plan_only",
                    "resume_replacement": True,
                    "failure_category": "INVALID_RECEIPT",
                    "local_preflight_reason": local_preflight_reason,
                    "local_preflight_message": local_preflight,
                }
                if not execute:
                    return {**resume_result, "decision": decision_relative}
                if failed_path.exists() and preserved_failure.exists():
                    preserved = read_closed_json_artifact(
                        preserved_failure,
                        max_bytes=64 * 1024,
                        label="failed external replacement preserved failure",
                    )
                    if preserved != replacement_failure:
                        raise ValueError("failed external replacement preserved failure mismatch")
                    failed_path.unlink()
                elif failed_path.exists():
                    preserved_failure.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(failed_path, preserved_failure)
                state["status"] = "active"
                state.pop("error_type", None)
                state.pop("error_code", None)
                state.pop("failure_category", None)
                state.pop("transport_attempts", None)
                state.pop("result", None)
                _write_state(state_root, state)
                os.replace(job_root / "archive" / f"{replacement_job_id}.json", outbox_path)
                return {
                    **resume_result,
                    "status": "replacement_requeued",
                    "decision": decision_relative,
                    "preserved_failure": str(preserved_failure.relative_to(state_root)),
                }
            publish_replacement()
            return {**result, "status": "already_replaced", "decision": decision_relative}

        if state.get("last_job_id") != source_job_id:
            raise ValueError("failed external replacement last job mismatch")
        if _known_request_locations(job_root, replacement_job_id):
            raise ValueError("failed external replacement request already exists without decision")
        if (job_root / "inbox" / f"{replacement_job_id}.json").exists() or (
            job_root / "failed" / f"{replacement_job_id}.json"
        ).exists():
            raise ValueError("failed external replacement already has provider outcome")
        if not execute:
            return result

        decision: dict[str, Any] = {**stable_decision, "created_at": _now()}
        atomic_write_json(staging_path, replacement_request)
        validate_staged_request()
        if hashlib.sha256(staging_path.read_bytes()).hexdigest() != replacement_request_sha256:
            raise ValueError("failed external replacement request write drift")
        atomic_write_json(decision_path, decision)
        persist_identity_receipt()
        state["status"] = "active"
        state["last_job_id"] = replacement_job_id
        state["failed_external_job_replacement"] = state_receipt
        state["identity_replacement_receipt"] = identity_receipt_relative
        state.pop("error_type", None)
        state.pop("error_code", None)
        state.pop("failure_category", None)
        state.pop("transport_attempts", None)
        state.pop("result", None)
        _write_state(state_root, state)
        publish_replacement()
        return {**result, "status": "replacement_created", "decision": decision_relative}


def _write_state(queue_root: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = _now()
    atomic_write_json(_state_path(str(state["run_id"]), queue_root), state)


def _recover_failed_external_job_replacement_result(
    state: Mapping[str, Any],
    job_queue_root: Path,
) -> dict[str, Any]:
    receipt = state.get("failed_external_job_replacement")
    if type(receipt) is not dict or set(receipt) != {
        "decision",
        "source_job_id",
        "replacement_job_id",
        "request_sha256",
        "namespace",
        "lane",
        "correlation_id",
        "authority_digest",
        "replacement_lineage_id",
    }:
        raise ValueError("failed external replacement recovery receipt is invalid")
    source_job_id = str(receipt["source_job_id"])
    source_request = read_closed_json_artifact(
        job_queue_root / "archive" / f"{source_job_id}.json",
        max_bytes=512 * 1024,
        label="failed external replacement recovery source request",
    )
    validate_external_request(source_request)
    if (
        source_request.get("job_id") != source_job_id
        or source_request.get("request_sha256") != receipt["request_sha256"]
        or source_request.get("namespace") != receipt["namespace"]
        or state.get("last_job_id") != receipt["replacement_job_id"]
        or state.get("correlation_id") != receipt["correlation_id"]
    ):
        raise ValueError("failed external replacement recovery identity mismatch")
    external_result = consume_external_response(job_queue_root, source_request)
    return {
        "status": "complete",
        "run_id": state["run_id"],
        "recovered_failed_external_job": {
            "decision": receipt["decision"],
            "source_job_id": source_job_id,
            "replacement_job_id": receipt["replacement_job_id"],
        },
        "external_result": external_result,
    }


def _advance(
    queue_root: Path,
    state: dict[str, Any],
    tick: Tick,
    *,
    job_queue_root: Path | None = None,
) -> str:
    try:
        run_path = Path(str(state["run_dir"]))
        if "create_input" in state or (run_path / "brief.json").is_file():
            pipeline.validate_registered_create_input(state, _brief(run_path))
        effective_job_root = job_queue_root or queue_root
        if (
            not (run_path / "brief.json").is_file()
            and isinstance(state.get("failed_external_job_replacement"), dict)
        ):
            result = _recover_failed_external_job_replacement_result(
                state,
                effective_job_root,
            )
        else:
            result = tick(run_path, effective_job_root)
    except ExternalJobPending as pending:
        state["status"] = "active"
        state["last_job_id"] = pending.job_id
        state.pop("error_type", None)
        state.pop("error_code", None)
        state.pop("failure_category", None)
        state.pop("transport_attempts", None)
        _write_state(queue_root, state)
        return "pending"
    except ExternalJobFailed as failed:
        state["status"] = "failed"
        state["last_job_id"] = failed.job_id
        state["error_type"] = failed.error_type
        if failed.error_code is not None:
            state["error_code"] = failed.error_code
        else:
            state.pop("error_code", None)
        if failed.failure_category != "INVALID_RECEIPT":
            state["failure_category"] = failed.failure_category
        else:
            state.pop("failure_category", None)
        state["transport_attempts"] = failed.transport_attempts
        _write_state(queue_root, state)
        return "failed"
    except publisher.CapacityStopHold:
        raise  # 停線由 cycle_once 結束整輪；run 狀態原封不動。
    except publisher.LocaleQuotaFull:
        # 暫時未取得送稿准入，沿原任務等待；保留既有 job 與全部重試歷史。
        state["status"] = "active"
        _write_state(queue_root, state)
        return "pending"
    except Exception as error:
        state["status"] = "failed"
        state["error_type"] = type(error).__name__
        state.pop("error_code", None)
        state.pop("failure_category", None)
        state.pop("transport_attempts", None)
        _write_state(queue_root, state)
        return "failed"
    state["status"] = "complete"
    state["result"] = result
    state.pop("error_type", None)
    state.pop("error_code", None)
    state.pop("failure_category", None)
    state.pop("transport_attempts", None)
    _write_state(queue_root, state)
    return "complete"


def _retained_provider_job_failure(state: dict[str, Any], job_root: Path) -> bool:
    """只將原回件已驗證且已留存的 provider 工作失敗與週期故障分開。"""
    job_id = state.get("last_job_id")
    if (
        state.get("status") != "failed"
        or state.get("failure_category") != "PROVIDER_UNAVAILABLE"
        or not isinstance(job_id, str)
        or JOB_ID_PATTERN.fullmatch(job_id) is None
    ):
        return False
    try:
        request = read_closed_json_artifact(
            job_root / "archive" / f"{job_id}.json",
            max_bytes=MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES,
            label="retained provider request",
        )
        failure = validate_external_failure_receipt(job_root, request)
        return (
            request["job_id"] == job_id
            and request["namespace"] == hashlib.sha256(state["run_id"].encode()).hexdigest()[:24]
            and classify_external_failure(failure) == "PROVIDER_UNAVAILABLE"
            and failure["error_type"] == "GeminiApiFailure"
            and failure.get("error_code") == "API_HTTP_ERROR"
            and type(failure.get("http_status")) is int
            and 500 <= failure["http_status"] <= 599
            and failure.get("http_status_class") == "5xx"
            and failure["error_type"] == state.get("error_type")
            and failure.get("error_code") == state.get("error_code")
            and state.get("transport_attempts") == request.get("transport_attempt", 0) + 1
            and not any((job_root / folder / f"{job_id}.json").exists()
                        for folder in ("outbox", "processing"))
        )
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        # 缺件／來源不符一律保留原週期失敗，不能用分類字串掩蓋完整性錯誤。
        return False


def _active_states(queue_root: Path) -> list[dict[str, Any]]:
    states = []
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("status") == "active":
            states.append(state)
    return sorted(
        states,
        key=lambda state: (
            str(state.get("updated_at") or ""),
            str(state.get("registered_at") or ""),
            str(state.get("run_id") or ""),
        ),
    )


def _active_run_integrity_block_summary(run_id: object, active_count: int) -> dict[str, Any]:
    return {
        "status": "blocked",
        "reason": "active run registry is dangling",
        "run_id": run_id if type(run_id) is str else "unknown",
        "active": active_count,
        "complete": 0,
        "failed": 0,
        "runner": {"status": "idle"},
        "new_matrix_sweep": None,
        "legacy_sweep": None,
    }


def _validated_legacy_translation_lane_authority(
    state: dict[str, Any],
    brief: dict[str, Any],
    *,
    require_partial_state: bool = False,
) -> str:
    if require_partial_state and (
        "routing_schema_version" in state
        or "mode" in state
        or "lane" not in state
    ):
        raise ValueError("active run routing is not legacy translation partial state")
    envelope = _validate_identity_envelope(state.get("identity_envelope"))
    if envelope["mode"] != "translate_existing":
        raise ValueError("active run registry identity is invalid")
    _mode, state_lane = _validate_mode_lane_pair(envelope["mode"], state.get("lane"))
    if state_lane != envelope["lane"]:
        raise ValueError("active run registry identity is invalid")
    if brief.get("mode") != "translate_existing":
        raise ValueError("active run registry identity is invalid")
    brief_lane = brief.get("lane")
    if brief_lane is not None:
        _mode, validated_brief_lane = _validate_mode_lane_pair(
            envelope["mode"],
            brief_lane,
        )
        if validated_brief_lane != state_lane:
            raise ValueError("active run registry identity is invalid")
    observed_envelope = _build_identity_envelope(
        envelope["mode"],
        state_lane,
        _identity_article_ids_from_brief(brief),
    )
    if observed_envelope != envelope:
        raise ValueError("active run registry identity is invalid")
    return state_lane


def _active_run_integrity_block(
    states: list[dict[str, Any]],
    *,
    exact_run_ids: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    for state in states:
        run_id = state.get("run_id")
        run_dir_value = state.get("run_dir")
        try:
            if (
                type(run_id) is not str
                or EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None
            ):
                raise ValueError("active run registry identity is invalid")
            if (
                exact_run_ids is not None
                and run_id in exact_run_ids
                and isinstance(state.get("failed_external_job_replacement"), dict)
            ):
                continue
            if type(run_dir_value) is not str:
                raise ValueError("active run registry identity is invalid")
            run_dir = Path(run_dir_value)
            canonical_run_dir = run_dir.resolve(strict=True)
            if (
                not run_dir.is_absolute()
                or run_dir.is_symlink()
                or not run_dir.is_dir()
                or canonical_run_dir != run_dir
            ):
                raise ValueError("active run registry identity is invalid")
            brief = _brief(canonical_run_dir)
            if brief.get("run_id") != run_id:
                raise ValueError("active run registry identity is invalid")
            envelope_value = state.get("identity_envelope")
            if envelope_value is not None:
                envelope = _validate_identity_envelope(envelope_value)
                if (
                    brief.get("mode") == "translate_existing"
                    and brief.get("lane") is None
                ):
                    state_lane = _validated_legacy_translation_lane_authority(
                        state,
                        brief,
                    )
                    observed_envelope = _build_identity_envelope(
                        envelope["mode"],
                        state_lane,
                        _identity_article_ids_from_brief(brief),
                    )
                else:
                    observed_envelope = _identity_envelope_from_brief(brief)
                if observed_envelope != envelope:
                    raise ValueError("active run registry identity is invalid")
            pipeline.validate_create_input(state, brief)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return _active_run_integrity_block_summary(run_id, len(states))
    return None


def _known_run_ids(queue_root: Path) -> frozenset[str]:
    run_ids: set[str] = set()
    runs_root = queue_root / "runs"
    for path in sorted(runs_root.glob("*.json")) if runs_root.exists() else []:
        state = json.loads(path.read_text(encoding="utf-8"))
        run_id = state.get("run_id")
        if isinstance(run_id, str) and run_id:
            run_ids.add(run_id)
    return frozenset(run_ids)


def _failed_states(queue_root: Path) -> list[dict[str, Any]]:
    states = []
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("status") == "failed":
            states.append(state)
    return sorted(
        states,
        key=lambda state: (
            str(state.get("updated_at") or ""),
            str(state.get("registered_at") or ""),
            str(state.get("run_id") or ""),
        ),
    )


def _translation_review_rejected_states(
    queue_root: Path,
    legacy_article_ids: set[str],
    selected_run_ids: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    runs_root = queue_root / "runs"
    for path in sorted(runs_root.glob("*.json")) if runs_root.exists() else []:
        state = json.loads(path.read_text(encoding="utf-8"))
        if selected_run_ids is not None and str(state.get("run_id") or "") not in selected_run_ids:
            continue
        result = state.get("result")
        if (
            state.get("status") != "complete"
            or not isinstance(result, dict)
            or result.get("status") != "complete"
            or result.get("approved_by_reviewer") != 0
        ):
            continue
        lane = _lane_for_state_or_none(state, legacy_article_ids)
        if lane in {"i18n-new", "i18n-rewrite"}:
            states.append(state)
    return sorted(
        states,
        key=lambda state: (
            str(state.get("updated_at") or ""),
            str(state.get("registered_at") or ""),
            str(state.get("run_id") or ""),
        ),
    )


def _translation_review_reject_summary(
    queue_root: Path,
    legacy_article_ids: set[str],
    selected_run_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    states = _translation_review_rejected_states(queue_root, legacy_article_ids, selected_run_ids)
    if selected_run_ids is not None:
        states = [
            state
            for state in states
            if str(state.get("run_id") or "") in selected_run_ids
        ]
    by_lane = {"i18n-new": 0, "i18n-rewrite": 0}
    run_ids: list[str] = []
    for state in states:
        lane = _lane_for_state_or_none(state, legacy_article_ids)
        if lane in by_lane:
            by_lane[lane] += 1
        run_ids.append(str(state["run_id"]))
    return {
        "review_rejected": len(run_ids),
        "review_rejected_run_ids": run_ids,
        "by_lane": by_lane,
    }


def _lane_queue_root(queue_root: Path, lane: str) -> Path:
    if lane not in CONTENT_LANES:
        raise ValueError(f"unknown content lane: {lane}")
    return queue_root / "lanes" / lane


def _lane_for_state(
    state: dict[str, Any],
    legacy_article_ids: set[str],
    queue_root: Path | None = None,
) -> str:
    routing_version = state.get("routing_schema_version")
    if (
        "routing_schema_version" not in state
        and "mode" not in state
        and "lane" in state
    ):
        brief = _read_run_brief_from_state(state)
        if not isinstance(brief, dict):
            raise ValueError("active run brief is unavailable")
        return _validated_legacy_translation_lane_authority(
            state,
            brief,
            require_partial_state=True,
        )
    if routing_version is not None or "mode" in state or "lane" in state:
        if routing_version != ROUTING_SCHEMA_VERSION:
            raise ValueError("unknown active run routing schema")
        _mode, lane = _validate_mode_lane_pair(state.get("mode"), state.get("lane"))
        return lane
    brief = _read_run_brief_from_state(state)
    if not isinstance(brief, dict):
        raise ValueError("active run brief is unavailable")
    mode, lane = _routing_from_brief(brief, legacy_article_ids)
    if queue_root is not None:
        state["routing_schema_version"] = ROUTING_SCHEMA_VERSION
        state["mode"] = mode
        state["lane"] = lane
        _write_state(queue_root, state)
    return lane


def _lane_for_state_or_none(
    state: dict[str, Any],
    legacy_article_ids: set[str],
    queue_root: Path | None = None,
) -> str | None:
    try:
        return _lane_for_state(state, legacy_article_ids, queue_root)
    except ValueError:
        return None


def _new_matrix_locale_order(queue_root: Path, locales: Iterable[str]) -> list[str]:
    """從既有登記時間／run識別衍生讓位次序，不保存第二個cursor。"""
    selected = list(locales)
    latest = {locale: (0.0, "") for locale in selected}
    for path in sorted((queue_root / "runs").glob("*.json")):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("status") == "reserved" or (state.get("identity_envelope") or {}).get("mode") != "create":
                continue
            binding = state.get("create_input")
            locale = (binding.get("source") or {}).get("locale") if isinstance(binding, dict) else "zh-TW"
            if locale not in latest:
                continue
            stamped = datetime.fromisoformat(state["registered_at"])
            if stamped.tzinfo is None:
                continue
            latest[locale] = max(latest[locale], (stamped.timestamp(), str(state["run_id"])))
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            # 這只是排序線索；原registry／身分准入仍負責拒絕未知原件，不補造歷史。
            continue
    return sorted(selected, key=lambda locale: (latest[locale], selected.index(locale)))


def _select_lane_states(
    states: list[dict[str, Any]],
    legacy_article_ids: set[str],
    queue_root: Path | None = None, *, new_matrix_locales: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """每條 lane 固定推進最早註冊的 run，直到它進入終態。"""
    if new_matrix_locales is not None:
        locales = tuple(new_matrix_locales)
        if len(set(locales)) != len(locales):
            raise ValueError("matrix locales must be unique")
        for locale in locales:
            pipeline._locale_matrix_paths(locale)
        keys = [("new", locale) for locale in locales]
        keys.extend((lane, None) for lane in CONTENT_LANES if lane != "new")
        grouped = {}
        for state in sorted(states, key=lambda item: (str(item.get("registered_at") or ""), str(item.get("run_id") or ""))):
            lane = _lane_for_state_or_none(state, legacy_article_ids, queue_root)
            if lane is None:
                continue
            binding = state.get("create_input")
            locale = (binding.get("source") or {}).get("locale") if isinstance(binding, dict) else "zh-TW"
            key = (lane, locale if lane == "new" else None)
            if key in keys:
                grouped.setdefault(key, state)
        # 不能沿舊len(CONTENT_LANES)提早break，或用舊lane鍵取回語系分組。
        return [grouped[key] for key in keys if key in grouped]
    selected: dict[str, dict[str, Any]] = {}
    ordered_states = sorted(
        states,
        key=lambda state: (
            str(state.get("registered_at") or ""),
            str(state.get("run_id") or ""),
        ),
    )
    for state in ordered_states:
        lane = _lane_for_state_or_none(state, legacy_article_ids, queue_root)
        if lane is None:
            continue
        selected.setdefault(lane, state)
        if len(selected) == len(CONTENT_LANES):
            break
    return [selected[lane] for lane in CONTENT_LANES if lane in selected]


def _lane_summary(
    queue_root: Path,
    states: list[dict[str, Any]],
    legacy_article_ids: set[str],
) -> dict[str, dict[str, int]]:
    counts = {lane: 0 for lane in CONTENT_LANES}
    for state in states:
        lane = _lane_for_state_or_none(state, legacy_article_ids, queue_root)
        if lane is not None:
            counts[lane] += 1
    return {
        lane: {
            "active": counts[lane],
            "queued": len(list((_lane_queue_root(queue_root, lane) / "outbox").glob("*.json"))),
            "processing": len(list((_lane_queue_root(queue_root, lane) / "processing").glob("*.json"))),
        }
        for lane in CONTENT_LANES
    }


def _translation_replacement_reason(
    queue_root: Path,
    state: dict[str, Any],
    *,
    allow_existing_replacement: bool = False,
) -> str | None:
    run_id = str(state.get("run_id") or "")
    if (
        state.get("status") != "failed"
        or not run_id
        or run_id.endswith("-replacement-01")
        or (
            not allow_existing_replacement
            and _state_path(f"{run_id}-replacement-01", queue_root).exists()
        )
        or _translation_replacement_decision_path(queue_root, run_id).exists()
    ):
        return None
    if state.get("error_type") == "LocalePlanValidationError":
        return "LOCALE_PLAN_VALIDATION"
    category = state.get("failure_category")
    attempts = state.get("transport_attempts")
    if (
        category in {"NETWORK", "PROVIDER_UNAVAILABLE", "SCHEMA_INVALID_PAYLOAD"}
        and attempts == OUTBOX_MAX_TRANSPORT_RETRIES + 1
    ):
        return str(category)
    return None


def replace_failed_translation_run_exact(
    repo_root: Path,
    queue_root: Path,
    *,
    expected_run_id: str,
    expected_registry_digest: str,
    expected_run_dir: Path,
    execute: bool,
) -> dict[str, Any]:
    """精確驗證 terminal translation run，必要時只建立一次 replacement。"""
    run_dir = (root := queue_root.resolve()) / "translation-runs" / expected_run_id
    replacement_run_id = f"{expected_run_id}-replacement-01"
    replacement_run_dir = root / "translation-runs" / replacement_run_id
    replacement_state_path = _state_path(replacement_run_id, root)
    def preflight() -> tuple[dict[str, Any], dict[str, Any]]:
        state_path = _state_path(expected_run_id, root)
        if state_path.is_symlink() or state_path.parent.resolve(strict=True) != state_path.parent:
            raise ValueError("translation replacement registry path is not canonical")
        state = _read_run_state_by_id(expected_run_id, root)
        digest = _canonical_json_file_sha256(state)
        if digest != expected_registry_digest:
            raise ValueError("translation replacement registry digest differs")
        if (_active_run_integrity_block([state], exact_run_ids=frozenset({expected_run_id}))
                or not expected_run_dir.is_absolute() or expected_run_dir.is_symlink()
                or expected_run_dir != run_dir or state.get("run_dir") != str(run_dir)):
            raise ValueError("translation replacement run identity differs")
        brief_path = run_dir / "brief.json"
        if brief_path.is_symlink():
            raise ValueError("translation replacement brief path is not canonical")
        brief = multilingual._normalize_registered_translation_brief(_brief(run_dir), run_dir, trusted_state=state)
        lane = _lane_for_state(state, set())
        identity_brief = {**brief, "lane": lane}
        if (lane not in {"i18n-new", "i18n-rewrite"}
                or _validate_identity_envelope(state.get("identity_envelope"))
                != _identity_envelope_from_brief(identity_brief)):
            raise ValueError("translation replacement routing identity differs")
        reason = _translation_replacement_reason(root, state, allow_existing_replacement=True)
        if reason is None:
            raise ValueError("translation replacement source is not eligible")
        if reason == "LOCALE_PLAN_VALIDATION":
            attempts = run_dir / "attempts"
            if [path.name for path in sorted(attempts.iterdir())] != ["01", "02", "03"]:
                raise ValueError("translation replacement semantic budget differs")
            reviews = [read_closed_json_artifact(attempts / name / "review.json", max_bytes=512 * 1024, label="translation replacement prior review") for name in ("01", "02")]
            terminal = read_closed_json_artifact(attempts / "03" / "planning-result.json", max_bytes=64 * 1024, label="translation replacement terminal planning result")
            if (any(not any(item.get("verdict") == "REJECT" for item in review.get("articles", [])) for review in reviews)
                    or {key: terminal.get(key) for key in ("generation", "planning_contract_status", "terminal_stage")}
                    != {"generation": 3, "planning_contract_status": "PLANNING_CONTRACT_FAILURE", "terminal_stage": "PLANNING"}):
                raise ValueError("translation replacement terminal budget differs")
        source_loader = published_translation_source_loader(
            repo_root.resolve(),
            root,
            state,
            brief,
        )
        for article in brief["articles"]:
            current = source_loader(repo_root.resolve(), str(article["source_article_id"]))
            if multilingual.source_sha256(current) != article["source_sha256"]:
                raise ValueError("translation replacement source drift")
        paths = (replacement_run_dir, replacement_run_dir / "brief.json", replacement_state_path)
        if (any(path.is_symlink() for path in paths)
                or replacement_run_dir.parent.resolve(strict=True) != replacement_run_dir.parent
                or replacement_state_path.parent.resolve(strict=True) != replacement_state_path.parent
                or (replacement_run_dir.exists() and (not replacement_run_dir.is_dir() or replacement_run_dir.resolve(strict=True) != replacement_run_dir))):
            raise ValueError("translation replacement target path is not canonical")
        replacement_brief = {**brief, "run_id": replacement_run_id}
        expected_writes = [str(path) for path in paths[1:] if not path.exists()]
        if ((replacement_run_dir.exists() and {path.name for path in replacement_run_dir.iterdir()} not in (set(), {"brief.json"})) or (paths[1].exists() and _brief(replacement_run_dir) != replacement_brief)):
            raise ValueError("translation replacement brief collision")
        if replacement_state_path.exists():
            replacement_state = read_closed_json_artifact(replacement_state_path, max_bytes=64 * 1024, label="translation replacement state")
            fields = {"schema_version", "run_id", "run_dir", "status", "registered_at", "updated_at", "replacement_of", "replacement_reason"}
            identity_fields = {"routing_schema_version", "mode", "lane", "identity_envelope"}
            identity = {"run_id": replacement_run_id, "run_dir": str(replacement_run_dir), "replacement_of": expected_run_id, "replacement_reason": reason}
            if (set(replacement_state) not in (fields, fields | identity_fields) or replacement_state.get("schema_version") != 1
                    or replacement_state.get("status") != "active" or any(replacement_state.get(key) != value for key, value in identity.items())
                    or set(path.name for path in replacement_run_dir.iterdir()) != {"brief.json"}):
                raise ValueError("translation replacement is not pristine")
            if set(replacement_state) == fields | identity_fields and (
                replacement_state.get("routing_schema_version") != ROUTING_SCHEMA_VERSION
                or replacement_state.get("mode") != "translate_existing"
                or replacement_state.get("lane") != lane
                or _validate_identity_envelope(replacement_state.get("identity_envelope"))
                != _identity_envelope_from_brief(identity_brief)
            ):
                raise ValueError("translation replacement identity differs")
        namespace = hashlib.sha256(replacement_run_id.encode("utf-8")).hexdigest()[:24].encode()
        job_roots = [root, *(_lane_queue_root(root, lane_name) for lane_name in CONTENT_LANES)]
        if any(path.is_symlink() or (path.is_file() and namespace in path.read_bytes()) for job_root in job_roots for bucket in ("outbox", "processing", "inbox", "archive", "failed") for path in (job_root / bucket).glob("*")):
            raise ValueError("translation replacement has queue residue")
        receipt = {"status": "plan_only", "source_run_id": expected_run_id, "source_run_dir": str(run_dir), "source_registry_digest": digest, "replacement_run_id": replacement_run_id, "replacement_reason": reason, "replacement_run_dir": str(replacement_run_dir), "replacement_state_path": str(replacement_state_path), "proposed_lineage": {"replacement_of": expected_run_id, "replacement_reason": reason}, "expected_write_set": expected_writes, "runner_invoked": False, "provider_invoked": False, "publisher_invoked": False}
        return receipt, state
    receipt, state = preflight()
    if not execute:
        return receipt
    with _run_identity_lock(expected_run_id, root):
        locked_receipt, state = preflight()
        if locked_receipt != receipt:
            raise ValueError("translation replacement authority changed before execute")
        brief = multilingual.read_translation_brief_payload(run_dir / "brief.json")
        source_loader = published_translation_source_loader(
            repo_root.resolve(),
            root,
            state,
            brief,
        )
        replacement = multilingual.enqueue_translation_replacement(
            repo_root.resolve(),
            root,
            terminal_state=state,
            recovery_reason=str(receipt["replacement_reason"]),
            source_loader=source_loader,
        )
    return {
        **receipt,
        **{f"replacement_{key}": value for key, value in replacement.items()},
        "status": "already_exists" if not receipt["expected_write_set"] else "replacement_created",
        "source_terminal_preserved": True,
        "replacement_consumed": False,
    }


def _translation_replacement_identity_receipt_path(
    queue_root: Path,
    target_run_id: str,
) -> Path:
    if EXACT_RUN_ID_PATTERN.fullmatch(target_run_id) is None:
        raise ValueError("translation replacement identity target run id is invalid")
    return queue_root / "translation-replacement-identity-reconciliations" / f"{target_run_id}.json"


def _tree_file_digest_map(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("translation replacement run tree is invalid")
    digests: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("translation replacement run tree contains symlink")
        if path.is_file():
            digests[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def reconcile_translation_replacement_identity(
    queue_root: Path,
    *,
    source_run_id: str,
    target_run_id: str,
    target_registry_relative_path: str,
    expected_target_registry_digest: str,
    expected_target_run_dir: Path,
    publisher_state_root: Path,
    article_id: str,
    lane: str,
    reason: str,
    execute: bool,
) -> dict[str, Any]:
    """只對 exact complete replacement 補 missing identity_envelope。"""
    root = queue_root.resolve()
    expected_root_run_dir = (root / "translation-runs" / target_run_id).resolve()
    if expected_target_run_dir.is_symlink() or not expected_target_run_dir.is_dir():
        raise ValueError("translation replacement target run directory is invalid")
    target_run_dir = expected_target_run_dir.resolve(strict=True)
    if target_run_dir != expected_root_run_dir:
        raise ValueError("translation replacement target run directory differs")
    publisher_root = publisher_state_root.resolve()
    target_state_path = _state_path(target_run_id, root)
    if Path(target_registry_relative_path).is_absolute() or root / target_registry_relative_path != target_state_path:
        raise ValueError("translation replacement identity registry path differs")
    expected_identity = _build_identity_envelope("translate_existing", lane, [article_id])
    receipt_path = _translation_replacement_identity_receipt_path(root, target_run_id)
    receipt_relative = str(receipt_path.relative_to(root))
    lock_relative = str(_run_identity_lock_path(target_run_id, root).relative_to(root))

    def reject_if_published() -> None:
        if publisher_root.is_symlink() or not publisher_root.is_dir():
            raise ValueError("publisher state root is invalid")
        needle = target_run_id.encode("utf-8")
        for path in sorted(publisher_root.rglob("*")):
            if path.is_symlink():
                raise ValueError("publisher state root contains symlink")
            if path.is_file() and needle in path.read_bytes():
                raise ValueError("translation replacement publisher evidence exists")

    def identity_envelope_from_reconcile_brief(brief: dict[str, Any]) -> dict[str, Any]:
        if brief.get("mode") != "translate_existing":
            raise ValueError("translation replacement brief mode differs")
        articles = brief.get("articles")
        if not isinstance(articles, list) or len(articles) != 1 or not isinstance(articles[0], dict):
            raise ValueError("translation replacement brief article identity differs")
        article = articles[0]
        if set(article) != {"translation_id", "locale", "source_article_id", "source_path", "source_sha256", "source"}:
            raise ValueError("translation replacement brief article identity differs")
        locale = article.get("locale")
        source_article_id = article.get("source_article_id")
        source = article.get("source")
        if type(locale) is not str or not locale or type(source_article_id) is not str or source_article_id != article_id:
            raise ValueError("translation replacement brief article identity differs")
        if article.get("translation_id") != f"{article_id}:{locale}":
            raise ValueError("translation replacement brief translation identity differs")
        if (
            not isinstance(source, dict)
            or source.get("article_id") != article_id
            or type(source.get("canonical_path")) is not str
            or source.get("canonical_path") != article.get("source_path")
            or article.get("source_sha256") != multilingual.source_sha256(source)
        ):
            raise ValueError("translation replacement brief source identity differs")
        article_ids = [article_id]
        brief_lane = brief.get("lane")
        if brief_lane is None:
            return _build_identity_envelope("translate_existing", lane, article_ids)
        if brief_lane != lane:
            raise ValueError("translation replacement brief lane differs")
        return _identity_envelope_from_brief(brief)

    def validate_after_receipt(current_state: dict[str, Any], observed_digest: str) -> None:
        if not receipt_path.exists():
            raise ValueError("translation replacement identity receipt is required for replay")
        existing = read_closed_json_artifact(receipt_path, max_bytes=256 * 1024, label="translation replacement identity receipt")
        before = existing.get("before") if isinstance(existing, dict) else None
        if (
            type(existing) is not dict
            or existing.get("status") not in {"PREPARED", "RECONCILED"}
            or existing.get("action") != "reconcile_translation_replacement_identity"
            or existing.get("target_run_id") != target_run_id
            or existing.get("source_run_id") != source_run_id
            or existing.get("target_registry_path") != str(target_state_path.relative_to(root))
            or existing.get("before_digest") != expected_target_registry_digest
            or existing.get("after_digest") != observed_digest
            or existing.get("expected_before_digest") != expected_target_registry_digest
            or existing.get("expected_after_digest") != observed_digest
            or existing.get("after") != current_state
            or type(before) is not dict
            or _canonical_json_file_sha256(before) != expected_target_registry_digest
            or {**before, "identity_envelope": expected_identity} != current_state
        ):
            raise ValueError("translation replacement identity receipt differs")

    def build_plan() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        if target_state_path.is_symlink() or target_state_path.parent.resolve(strict=True) != target_state_path.parent:
            raise ValueError("translation replacement identity registry path is not canonical")
        matches = []
        for path in sorted((root / "runs").glob("*.json")):
            if path.is_symlink():
                raise ValueError("translation replacement identity registry contains symlink")
            try:
                candidate = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict) and candidate.get("run_id") == target_run_id:
                matches.append(path)
        if matches != [target_state_path]:
            raise ValueError("translation replacement identity target is not unique")
        target_state = _read_run_state_by_id(target_run_id, root)
        before_digest = _canonical_json_file_sha256(target_state)
        observed_identity = target_state.get("identity_envelope")
        if before_digest != expected_target_registry_digest:
            if observed_identity != expected_identity:
                raise ValueError("translation replacement identity registry digest differs")
            validate_after_receipt(target_state, before_digest)
        elif observed_identity is not None:
            validate_after_receipt(target_state, before_digest)
        source_state = _read_run_state_by_id(source_run_id, root)
        if (
            source_state.get("run_id") != source_run_id
            or target_state.get("run_id") != target_run_id
            or target_state.get("replacement_of") != source_run_id
            or target_state.get("replacement_reason") != reason
            or target_state.get("run_dir") != str(target_run_dir)
            or target_state.get("status") != "complete"
            or target_state.get("routing_schema_version") != ROUTING_SCHEMA_VERSION
            or target_state.get("mode") != "translate_existing"
            or target_state.get("lane") != lane
        ):
            raise ValueError("translation replacement identity target differs")
        required_fields = {"schema_version", "run_id", "run_dir", "status", "registered_at", "updated_at", "replacement_of", "replacement_reason", "routing_schema_version", "mode", "lane", "last_job_id", "result"}
        fields = set(target_state)
        if fields not in (required_fields, required_fields | {"identity_envelope"}):
            raise ValueError("translation replacement identity target shape differs")
        result = target_state.get("result")
        if (
            type(result) is not dict
            or set(result) != {"approved_by_reviewer", "candidate", "review", "run_id", "status"}
            or result.get("approved_by_reviewer") != 0
            or result.get("candidate") != str(target_run_dir / "candidate.json")
            or result.get("review") != str(target_run_dir / "review.md")
            or result.get("run_id") != target_run_id
            or result.get("status") != "complete"
        ):
            raise ValueError("translation replacement result identity differs")
        if not isinstance(target_state.get("last_job_id"), str) or not target_state["last_job_id"]:
            raise ValueError("translation replacement last job differs")
        brief = _brief(target_run_dir)
        if identity_envelope_from_reconcile_brief(brief) != expected_identity:
            raise ValueError("translation replacement brief identity differs")
        tree_digests = _tree_file_digest_map(target_run_dir)
        attempts = target_run_dir / "attempts"
        if (
            {path.name for path in target_run_dir.iterdir()} != {"brief.json", "candidate.json", "review.json", "attempts", "continuation"}
            or not attempts.is_dir()
            or {path.name for path in attempts.iterdir()} != {"01", "02", "03"}
        ):
            raise ValueError("translation replacement run tree shape differs")
        required_tree = {"brief.json", "candidate.json", "review.json"}
        attempt_files = {"article-operation.json", "candidate.json", "deterministic-findings.json", "external-candidate.json", "external-plan.json", "external-review.json", "locale-plan.json", "plan-operation.json", "planning-result.json", "review.json", "reviewer-operation.json"}
        if (
            not required_tree.issubset(tree_digests)
            or any(not (attempts / name).is_dir() for name in ("01", "02", "03"))
            or any({path.name for path in (attempts / name).iterdir()} != attempt_files for name in ("01", "02", "03"))
            or any(not (attempts / name / file_name).is_file() for name in ("01", "02", "03") for file_name in attempt_files)
            or not (target_run_dir / "continuation").is_dir()
            or any((target_run_dir / "continuation").iterdir())
        ):
            raise ValueError("translation replacement run tree shape differs")
        if (
            tree_digests["candidate.json"] != tree_digests["attempts/03/candidate.json"]
            or tree_digests["review.json"] != tree_digests["attempts/03/review.json"]
        ):
            raise ValueError("translation replacement root mirror differs")
        if any(path.startswith("attempts/04") or "replacement-02" in path or "publish" in path or "ledger" in path for path in tree_digests):
            raise ValueError("translation replacement run tree contains forbidden evidence")
        reject_if_published()
        if target_state.get("identity_envelope") is None:
            after_state = {**target_state, "identity_envelope": expected_identity}
            status = "plan_only"
            missing_fields = ["identity_envelope"]
        elif _validate_identity_envelope(target_state.get("identity_envelope")) == expected_identity:
            after_state = dict(target_state)
            status = "already_reconciled"
            missing_fields = []
        else:
            raise ValueError("translation replacement identity envelope differs")
        after_digest = _canonical_json_file_sha256(after_state)
        receipt = {
            "schema_version": 1,
            "status": status,
            "action": "reconcile_translation_replacement_identity",
            "source_run_id": source_run_id,
            "target_run_id": target_run_id,
            "target_registry_path": str(target_state_path.relative_to(root)),
            "target_run_dir": str(target_run_dir),
            "article_id": article_id,
            "lane": lane,
            "reason": reason,
            "missing_fields": missing_fields,
            "planned_mutation_count": 0,
            "expected_write_set": [lock_relative, receipt_relative, str(target_state_path.relative_to(root))],
            "before_digest": before_digest,
            "after_digest": after_digest,
            "expected_before_digest": before_digest,
            "expected_after_digest": after_digest,
            "expected_identity_envelope": expected_identity,
            "run_tree_digests": tree_digests,
            "receipt": receipt_relative,
            "runner_invoked": False,
            "provider_invoked": False,
            "publisher_invoked": False,
            "promotion_invoked": False,
        }
        return receipt, target_state, after_state

    if not execute:
        receipt, _before_state, _after_state = build_plan()
        return receipt
    with _run_identity_lock(target_run_id, root):
        locked, before_state, after_state = build_plan()
        if locked["before_digest"] == locked["after_digest"]:
            return {**locked, "status": "already_reconciled"}
        prepared = {**locked, "status": "PREPARED", "before": before_state, "after": after_state}
        if receipt_path.exists():
            existing = read_closed_json_artifact(receipt_path, max_bytes=256 * 1024, label="translation replacement identity receipt")
            if (
                type(existing) is not dict
                or existing.get("status") not in {"PREPARED", "RECONCILED"}
                or existing.get("action") != prepared["action"]
                or existing.get("target_run_id") != target_run_id
                or existing.get("source_run_id") != source_run_id
                or existing.get("before_digest") != prepared["before_digest"]
                or existing.get("after_digest") != prepared["after_digest"]
                or existing.get("before") != before_state
                or existing.get("after") != after_state
            ):
                raise ValueError("translation replacement identity receipt differs")
        else:
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            _write_json_exclusive(receipt_path, prepared)
        current = _read_run_state_by_id(target_run_id, root)
        if current == before_state:
            atomic_write_json(target_state_path, after_state)
        elif current != after_state:
            raise ValueError("translation replacement identity registry changed after receipt")
        final_state = _read_run_state_by_id(target_run_id, root)
        if final_state != after_state:
            raise ValueError("translation replacement identity registry changed during update")
        final_receipt = {**prepared, "status": "RECONCILED"}
        atomic_write_json(receipt_path, final_receipt)
        return {**locked, "status": "reconciled", "receipt": receipt_relative}


def seed_failed_translation_replacements(
    repo_root: Path,
    queue_root: Path,
    *,
    legacy_article_ids: set[str],
) -> dict[str, Any]:
    """每條 i18n lane 最多補一個 terminal run replacement。"""
    root = queue_root.resolve()
    busy_lanes: set[str] = set()
    for state in _active_states(root):
        if not state.get("replacement_of"):
            continue
        try:
            lane = _lane_for_state(state, legacy_article_ids, root)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if lane in {"i18n-new", "i18n-rewrite"}:
            busy_lanes.add(lane)

    selected: dict[str, tuple[dict[str, Any], str]] = {}
    for state in _failed_states(root):
        reason = _translation_replacement_reason(root, state)
        if reason is None:
            continue
        try:
            lane = _lane_for_state(state, legacy_article_ids, root)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if (
            lane not in {"i18n-new", "i18n-rewrite"}
            or lane in busy_lanes
            or lane in selected
        ):
            continue
        selected[lane] = (state, reason)

    created_run_ids: list[str] = []
    skipped: list[dict[str, str]] = []
    for lane in ("i18n-new", "i18n-rewrite"):
        selected_item = selected.get(lane)
        if selected_item is None:
            continue
        state, reason = selected_item
        try:
            brief = multilingual.read_translation_brief_payload(
                root / "translation-runs" / str(state["run_id"]) / "brief.json"
            )
            source_loader = published_translation_source_loader(
                repo_root.resolve(),
                root,
                state,
                brief,
            )
            replacement = multilingual.enqueue_translation_replacement(
                repo_root,
                root,
                terminal_state=state,
                recovery_reason=reason,
                source_loader=source_loader,
            )
        except ValueError as error:
            closed_reason = (
                "SOURCE_DRIFT"
                if str(error) == "translation replacement source drift"
                else "INVALID_TERMINAL_STATE"
            )
            atomic_write_json(
                _translation_replacement_decision_path(root, str(state["run_id"])),
                {
                    "schema_version": 1,
                    "run_id": str(state["run_id"]),
                    "status": "skipped",
                    "reason": closed_reason,
                    "recorded_at": _now(),
                },
            )
            skipped.append({"run_id": str(state["run_id"]), "reason": closed_reason})
            continue
        created_run_ids.append(replacement["run_id"])
    summary: dict[str, Any] = {
        "status": "seeded" if created_run_ids else "idle",
        "created": len(created_run_ids),
        "created_run_ids": created_run_ids,
    }
    if skipped:
        summary["skipped"] = skipped
    return summary


def _migrate_pending_jobs(
    queue_root: Path,
    states: list[dict[str, Any]],
    legacy_article_ids: set[str],
) -> dict[str, int]:
    """把舊 shared outbox 的 pending job 原子搬到對應 lane。"""
    lane_by_namespace: dict[str, str] = {}
    for state in states:
        run_id = state.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            continue
        lane = _lane_for_state_or_none(state, legacy_article_ids, queue_root)
        if lane is None:
            continue
        lane_by_namespace[hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]] = lane
    moved = {lane: 0 for lane in CONTENT_LANES}
    outbox = queue_root / "outbox"
    for source in sorted(outbox.glob("*.json")) if outbox.exists() else []:
        try:
            request = json.loads(source.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        namespace = re.sub(r"-r[0-9]+$", "", str(request.get("namespace") or ""))
        lane = lane_by_namespace.get(namespace)
        if lane is None:
            continue
        target = _lane_queue_root(queue_root, lane) / "outbox" / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise ValueError(f"lane job collision: {source.name}")
        try:
            os.replace(source, target)
        except FileNotFoundError:
            continue
        moved[lane] += 1
    return moved


def _read_run_brief_from_state(state: dict[str, Any]) -> dict[str, Any] | None:
    run_dir = Path(str(state.get("run_dir") or ""))
    path = run_dir / "brief.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _identity_replacement_evidence_envelope(
    queue_root: Path,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    value = state.get("identity_replacement_receipt")
    if value is None:
        return None
    if type(value) is not str or not value or Path(value).is_absolute():
        raise ValueError("legacy run identity evidence path is invalid")
    root = queue_root.resolve()
    replacement_state = state.get("failed_external_job_replacement")
    required_state_fields = {
        "decision",
        "source_job_id",
        "replacement_job_id",
        "request_sha256",
        "namespace",
        "lane",
        "correlation_id",
        "authority_digest",
        "replacement_lineage_id",
    }
    if type(replacement_state) is not dict or set(replacement_state) != required_state_fields:
        raise ValueError("legacy run identity replacement binding is invalid")
    source_job_id = replacement_state.get("source_job_id")
    replacement_job_id = replacement_state.get("replacement_job_id")
    request_sha256 = replacement_state.get("request_sha256")
    lane = replacement_state.get("lane")
    if (
        type(source_job_id) is not str
        or JOB_ID_PATTERN.fullmatch(source_job_id) is None
        or type(replacement_job_id) is not str
        or JOB_ID_PATTERN.fullmatch(replacement_job_id) is None
        or type(request_sha256) is not str
        or SHA256_PATTERN.fullmatch(request_sha256) is None
        or lane not in CONTENT_LANES
        or state.get("last_job_id") != replacement_job_id
        or state.get("correlation_id") != replacement_state.get("correlation_id")
    ):
        raise ValueError("legacy run identity replacement binding is invalid")
    expected_receipt = Path("identity-replacement-receipts") / f"{source_job_id}.json"
    if Path(value) != expected_receipt:
        raise ValueError("legacy run identity evidence path is not canonical")
    path = root / expected_receipt
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise ValueError("legacy run identity evidence is missing") from error
    if (
        path.is_symlink()
        or not path.is_file()
        or resolved == root
        or not resolved.is_relative_to(root)
    ):
        raise ValueError("legacy run identity evidence path is invalid")
    try:
        evidence = read_closed_json_artifact(
            path,
            max_bytes=64 * 1024,
            label="legacy run identity replacement receipt",
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError("legacy run identity evidence is invalid") from error
    if type(evidence) is not dict or set(evidence) != {
        "schema_version",
        "run_id",
        "source_job_id",
        "request_sha256",
        "decision",
        "identity_envelope",
    }:
        raise ValueError("legacy run identity evidence is invalid")
    if (
        evidence.get("schema_version") != 1
        or evidence.get("run_id") != state.get("run_id")
        or evidence.get("source_job_id") != source_job_id
        or evidence.get("request_sha256") != request_sha256
        or evidence.get("decision") != replacement_state.get("decision")
    ):
        raise ValueError("legacy run identity evidence is invalid")

    root_decision = Path("failed-external-job-replacements") / f"{source_job_id}.json"
    lane_decision = Path("lanes") / str(lane) / root_decision
    decision_relative = evidence.get("decision")
    if type(decision_relative) is not str or Path(decision_relative) not in {root_decision, lane_decision}:
        raise ValueError("legacy run identity decision path is not canonical")
    decision_path = root / Path(decision_relative)
    job_root = root if Path(decision_relative) == root_decision else _lane_queue_root(root, str(lane))
    try:
        decision = read_closed_json_artifact(
            decision_path,
            max_bytes=64 * 1024,
            label="legacy run identity replacement decision",
        )
        source_locations = _known_request_locations(job_root, source_job_id)
        source_archive = job_root / "archive" / f"{source_job_id}.json"
        if source_locations != [("archive", source_archive)]:
            raise ValueError("legacy run identity source request is ambiguous")
        source_request = read_closed_json_artifact(
            source_archive,
            max_bytes=512 * 1024,
            label="legacy run identity source request",
        )
        validate_external_request(source_request)
        validate_external_failure_receipt(job_root, source_request)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError("legacy run identity trace is invalid") from error
    if (
        source_request.get("job_id") != source_job_id
        or source_request.get("request_sha256") != request_sha256
        or source_request.get("namespace") != replacement_state.get("namespace")
    ):
        raise ValueError("legacy run identity source binding is invalid")

    replacement_request = build_external_replacement_request(
        source_request,
        authority_digest=str(replacement_state.get("authority_digest")),
    )
    replacement_locations = _known_request_locations(job_root, replacement_job_id)
    if len(replacement_locations) != 1:
        raise ValueError("legacy run identity replacement request is ambiguous")
    persisted_replacement = read_closed_json_artifact(
        replacement_locations[0][1],
        max_bytes=512 * 1024,
        label="legacy run identity replacement request",
    )
    validate_external_request(persisted_replacement)
    if persisted_replacement != replacement_request:
        raise ValueError("legacy run identity replacement request mismatch")
    lineage = replacement_request["replacement"]
    expected_decision = {
        "schema_version": 1,
        "status": "replacement_created",
        "action": "replace_failed_external_job",
        "run_id": state.get("run_id"),
        "lane": lane,
        "correlation_id": state.get("correlation_id"),
        "namespace": replacement_state.get("namespace"),
        "source_job_id": source_job_id,
        "replacement_job_id": replacement_job_id,
        "request_sha256": request_sha256,
        "model": source_request.get("model"),
        "role": source_request.get("role"),
        "source_transport_attempt": source_request.get("transport_attempt", 0),
        "authority_digest": replacement_state.get("authority_digest"),
        "replacement_lineage_id": lineage["lineage_id"],
        "request_file_sha256": _canonical_json_file_sha256(replacement_request),
        "from": "archive+failed",
        "to": "outbox",
    }
    if (
        type(decision) is not dict
        or set(decision) != set(expected_decision) | {"created_at"}
        or _failed_replacement_stable_identity(decision) != expected_decision
        or type(decision.get("created_at")) is not str
        or not decision["created_at"]
        or replacement_state.get("replacement_lineage_id") != lineage["lineage_id"]
    ):
        raise ValueError("legacy run identity replacement decision mismatch")
    return _validate_identity_envelope(evidence.get("identity_envelope"))


def _identity_envelope_for_state(
    queue_root: Path,
    state_path: Path,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    envelope_value = state.get("identity_envelope")
    if envelope_value is not None:
        return _validate_identity_envelope(envelope_value)

    evidence: dict[str, Any] | None = None
    run_id = state.get("run_id")
    run_dir_value = state.get("run_dir")
    if (
        type(run_id) is str
        and EXACT_RUN_ID_PATTERN.fullmatch(run_id) is not None
        and type(run_dir_value) is str
    ):
        run_dir = Path(run_dir_value)
        try:
            canonical_run_dir = run_dir.resolve(strict=True)
            if (
                run_dir.is_absolute()
                and not run_dir.is_symlink()
                and run_dir.is_dir()
                and canonical_run_dir == run_dir
            ):
                brief = _brief(canonical_run_dir)
                if brief.get("run_id") == run_id:
                    identity_brief = brief
                    if brief.get("mode") == "translate_existing" and brief.get("lane") is None:
                        identity_brief = {**brief, "lane": state.get("lane")}
                    evidence = _identity_envelope_from_brief(identity_brief)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            evidence = None

    brief_evidence = evidence
    if state.get("identity_source_request") is not None:
        raise ValueError("legacy run identity source request cannot authorize backfill")
    replacement_evidence = _identity_replacement_evidence_envelope(queue_root, state)
    if (
        brief_evidence is not None
        and replacement_evidence is not None
        and brief_evidence != replacement_evidence
    ):
        raise ValueError("legacy run identity evidence mismatch")
    evidence = replacement_evidence or brief_evidence
    if evidence is None:
        if state.get("status") in {"failed", "complete"}:
            return None
        raise ValueError("legacy run identity evidence is unavailable")
    if type(run_id) is not str or EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise ValueError("legacy run identity evidence is invalid")
    with _run_identity_lock(run_id, queue_root):
        current = json.loads(state_path.read_text(encoding="utf-8"))
        if current != state:
            if type(current) is dict and current.get("identity_envelope") is not None:
                current_envelope = _validate_identity_envelope(current["identity_envelope"])
                if current_envelope == evidence:
                    return current_envelope
            raise ValueError("legacy run identity registry changed during backfill")
        state["identity_envelope"] = evidence
        atomic_write_json(state_path, state)
    return evidence


def _article_ids_from_brief(brief: dict[str, Any] | None) -> set[str]:
    if not isinstance(brief, dict) or brief.get("mode") != "rewrite_existing_body":
        return set()
    articles = brief.get("articles")
    if not isinstance(articles, list):
        return set()
    return {str(article.get("article_id") or "") for article in articles if isinstance(article, dict) and article.get("article_id")}


def _create_article_ids_from_brief(brief: dict[str, Any] | None) -> set[str]:
    if not isinstance(brief, dict) or brief.get("mode") != "create":
        return set()
    articles = brief.get("articles")
    if not isinstance(articles, list):
        return set()
    article_ids: set[str] = set()
    for article in articles:
        if not isinstance(article, dict):
            continue
        target = article.get("target")
        if isinstance(target, dict) and target.get("id"):
            article_ids.add(str(target["id"]))
            continue
        if article.get("id"):
            article_ids.add(str(article["id"]))
    return article_ids


def _verified_closed_run_history(
    queue_root: Path, path: Path, state: dict[str, Any], context: dict[str, Any],
) -> bool:
    """原選題／准入／日額共讀封定證明；局部快取不授權恢復或補寫身分。"""
    # 原queue中的具名登記只在本次查詢內供namespace歸屬比對。
    run_id = state.get("run_id")
    if (isinstance(run_id, str) and path == _state_path(run_id, queue_root.resolve())
            and not path.is_symlink() and state.get("status") in {"active", "complete", "failed"}):
        try:
            _validate_identity_envelope(state.get("identity_envelope"))
        except (ValueError, TypeError, KeyError):
            pass  # 未證明者不可替現行請求背書；原入口仍核其餘身分權威。
        else:
            context.setdefault("known_namespaces", set()).add(hashlib.sha256(run_id.encode()).hexdigest()[:24])
    terminal = state.get("dangling_active_terminalization")
    preserved = state.get("runtime_preservation")
    if terminal is None and preserved is None and state.get("error_type") not in {
        "DanglingActiveRunTerminalized", "RuntimeCutoverPreserved",
    }:
        return False
    try:
        run_id = state["run_id"]
        if (not isinstance(run_id, str) or EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None
                or path != _state_path(run_id, queue_root.resolve()) or path.is_symlink()
                or state.get("status") != "failed" or (terminal is not None and preserved is not None)):
            raise ValueError("closed history registry is invalid")
        if preserved is not None:
            from scripts import pantheon_content_release_preservation as preservation
            # 一般業務讀者只認已讀回的歷史；原promotion同交易strict驗證不變。
            preservation._reserved_registry(path, state, context.setdefault("receipts", {}), historical=True,
                                            proof_context=context.get("proof_context"))
        else:
            if (not isinstance(terminal, dict)
                    or state.get("error_type") != "DanglingActiveRunTerminalized"):
                raise ValueError("closed history terminal proof is missing")
            receipt = _dangling_active_terminalization_path(queue_root, run_id)
            frozen = {p: p.read_bytes() for p in (path, receipt)}
            proof = read_dangling_active_terminalization(queue_root, expected_run_id=run_id,
                expected_run_dir=Path(state["run_dir"]),
                expected_registry_digest=str(terminal.get("before_digest") or ""),
                reason=str(terminal.get("reason") or ""))
            if proof.get("status") != "already_terminalized" or any(p.read_bytes() != raw for p, raw in frozen.items()):
                raise ValueError("closed history terminal proof changed")
            if state.get("last_job_id") or state.get("failed_external_job_replacement"):
                # 原終止CAS保留job歷史；只由原broker封存與完成回件證明已無在途工作。
                job_id = state.get("last_job_id")
                if not isinstance(job_id, str) or JOB_ID_PATTERN.fullmatch(job_id) is None:
                    raise ValueError("closed history has unresolved external job authority")
                archives = [root / "archive" / f"{job_id}.json"
                    for root in (queue_root, *sorted((queue_root / "lanes").glob("*")))
                    if (root / "archive" / f"{job_id}.json").is_file()]
                if len(archives) != 1:
                    raise ValueError("closed history has unresolved external job authority")
                archive = archives[0]
                job_root = archive.parent.parent
                records = [archive, job_root / "inbox" / f"{job_id}.json"]
                replacement = state.get("failed_external_job_replacement")
                if replacement is not None:
                    source_id = replacement.get("source_job_id") if isinstance(replacement, dict) else None
                    if not isinstance(source_id, str) or JOB_ID_PATTERN.fullmatch(source_id) is None:
                        raise ValueError("closed history has unresolved external job authority")
                    records += [job_root / "archive" / f"{source_id}.json",
                                job_root / "failed" / f"{source_id}.json",
                                failed_external_replacement_decision_path(job_root, source_id)]
                if any(not record.is_file() or record.is_symlink() or record.resolve() != record for record in records):
                    raise ValueError("closed history has unresolved external job authority")
                frozen.update({record: record.read_bytes() for record in records})
                request = json.loads(frozen[archive])
                if (not isinstance(request, dict) or request.get("job_id") != job_id
                        or request.get("namespace") != hashlib.sha256(run_id.encode()).hexdigest()[:24]):
                    raise ValueError("closed history has unresolved external job authority")
                if replacement is not None:
                    from scripts import agy_gemini_outbox as broker
                    source_request = json.loads(frozen[job_root / "archive" / f"{source_id}.json"])
                    if broker._load_failed_external_replacement(job_root, source_request) != request:
                        raise ValueError("closed history replacement authority differs")
                    _recover_failed_external_job_replacement_result(state, job_root)
                else:
                    consume_external_response(job_root, request)
                if any(record.read_bytes() != raw for record, raw in frozen.items()):
                    raise ValueError("closed history external evidence changed")
            context.setdefault("terminal_bytes", {}).update(frozen)
        context.setdefault("known_namespaces", set()).add(hashlib.sha256(run_id.encode()).hexdigest()[:24])
        if "namespaces" not in context:
            namespaces = set()
            for root in [queue_root, *sorted((queue_root / "lanes").glob("*"))]:
                for kind in ("approved", "outbox", "processing"):
                    for job in sorted((root / kind).glob("*.json*")):
                        if job.is_symlink() or not job.is_file():
                            raise ValueError("closed history current work is unknown")
                        request = json.loads(job.read_bytes())
                        if not isinstance(request, dict) or not isinstance(request.get("namespace"), str):
                            raise ValueError("closed history current work namespace is unknown")
                        namespaces.add(request["namespace"])
            context["namespaces"] = namespaces
        if hashlib.sha256(run_id.encode()).hexdigest()[:24] in context["namespaces"]:
            raise ValueError("closed history has current executable work")
        return True
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
        raise ValueError(f"closed run history authority is unknown: {error}") from error


def _assert_closed_history_unchanged(context: dict[str, Any]) -> None:
    """每次查詢退出前重核共用原件，避免局部receipt快取吞掉漂移。"""
    from scripts import pantheon_content_runtime_promotion as promotion
    if context.get("namespaces", set()) - context.get("known_namespaces", set()):
        raise ValueError("closed history current work has no verified registry owner")
    if (any(not promotion._pg_activation().file_identity_matches(view["identity"])
            for view in context.get("receipts", {}).values())
            or any(path.read_bytes() != raw for path, raw in context.get("terminal_bytes", {}).items())):
        raise ValueError("closed run history evidence changed during query")


def _registered_article_ids_by_locale(queue_root: Path, mode: str, *,
                                      publisher_state_root: Path | None = None) -> dict[str, set[str]]:
    """一次完整驗原 registry／歷史，結果僅供目前呼叫按語系取用。"""
    from scripts import pantheon_content_release_preservation as preservation
    by_locale: dict[str, set[str]] = {}
    owner_facts, _ = publisher._locale_named_owner_facts(queue_root, publisher_state_root)
    history_context: dict[str, Any] = {"known_namespaces": {f["namespace"] for f in owner_facts
        if f["valid"] and f["kind"] != "pending_seed"}}
    history_context["proof_context"] = preservation.history_proof_context(None, queue_root, publisher_state_root)
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("run registry is invalid") from error
        if type(state) is not dict:
            raise ValueError("run registry is invalid")
        if state.get("status") == "reserved":
            continue
        if _verified_closed_run_history(queue_root, path, state, history_context):
            continue
        envelope = _identity_envelope_for_state(queue_root, path, state)
        if envelope is None:
            continue
        binding = state.get("create_input")
        state_locale = (binding.get("source") or {}).get("locale", "zh-TW") if isinstance(binding, dict) else "zh-TW"
        if envelope["mode"] == mode:
            by_locale.setdefault(state_locale, set()).update(envelope["article_ids"])
    _assert_closed_history_unchanged(history_context)
    return by_locale


def _registered_article_ids_by_mode(queue_root: Path, mode: str, *, locale: str | None = None,
                                    publisher_state_root: Path | None = None) -> set[str]:
    by_locale = _registered_article_ids_by_locale(queue_root, mode, publisher_state_root=publisher_state_root)
    return set().union(*by_locale.values()) if locale is None else set(by_locale.get(locale, ()))


def _active_count_by_mode(queue_root: Path, mode: str, *, locale: str | None = None, eligible_run_ids: set[str] | None = None) -> int:
    count = 0
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("run registry is invalid") from error
        if state.get("status") != "active":
            continue
        envelope = _identity_envelope_for_state(queue_root, path, state)
        if envelope is None:
            raise ValueError("active run identity evidence is unavailable")
        binding = state.get("create_input")
        state_locale = (binding.get("source") or {}).get("locale", "zh-TW") if isinstance(binding, dict) else "zh-TW"
        if locale is not None and state_locale != locale:
            continue
        if envelope["mode"] == mode:
            if eligible_run_ids is not None and state["run_id"] not in eligible_run_ids:
                continue
            count += 1
    return count


def _campaign_version_from_brief(brief: dict[str, Any] | None) -> str | None:
    if not isinstance(brief, dict):
        return None
    value = brief.get("campaign_version")
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or "\n" in normalized or "\r" in normalized:
        return None
    return normalized


def _registered_rewrite_article_ids_for_campaign(queue_root: Path, campaign_version: str) -> set[str]:
    article_ids: set[str] = set()
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        brief = _read_run_brief_from_state(state)
        if _campaign_version_from_brief(brief) == campaign_version:
            article_ids.update(_article_ids_from_brief(brief))
    return article_ids


def _registered_rewrite_article_ids(queue_root: Path) -> set[str]:
    return _registered_article_ids_by_mode(queue_root, "rewrite_existing_body")


def _campaign_work_id(
    source_kind: str,
    article_id: str,
    locale: str,
    campaign_version: str,
) -> str:
    """回傳可重跑的 campaign work identity，不配置或寫入任何 runtime state。"""
    if source_kind not in {"matrix", "legacy"}:
        raise ValueError("campaign source kind is invalid")
    if not article_id or not locale or not campaign_version:
        raise ValueError("campaign identity fields must be non-empty")
    canonical = json.dumps(
        {
            "article_id": article_id,
            "campaign_version": campaign_version,
            "locale": locale,
            "source_kind": source_kind,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return f"apf-work-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:24]}"


def _translation_identities_in_queue(queue_root: Path, campaign_version: str) -> set[tuple[str, str]]:
    identities: set[tuple[str, str]] = set()
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        state = json.loads(path.read_text(encoding="utf-8"))
        brief = _read_run_brief_from_state(state)
        if (
            not isinstance(brief, dict)
            or brief.get("mode") != "translate_existing"
            or _campaign_version_from_brief(brief) != campaign_version
        ):
            continue
        articles = brief.get("articles")
        if not isinstance(articles, list):
            continue
        for article in articles:
            if not isinstance(article, dict):
                continue
            article_id = str(article.get("source_article_id") or "")
            locale = str(article.get("locale") or "")
            if article_id and locale:
                identities.add((article_id, locale))
    return identities


def build_campaign_dry_run_workset(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    campaign_version: str,
    locales: Iterable[str] = TRANSLATION_LOCALES,
) -> dict[str, Any]:
    """讀取既有來源與狀態，回傳四 lane 的純 dry-run campaign workset。"""
    if not isinstance(campaign_version, str):
        raise ValueError("campaign version and locales must be valid")
    campaign_version = campaign_version.strip()
    selected_locales = tuple(sorted(set(locales)))
    if (
        not campaign_version.strip()
        or "\n" in campaign_version
        or "\r" in campaign_version
        or not selected_locales
        or any(locale not in multilingual.SUPPORTED_LOCALES for locale in selected_locales)
    ):
        raise ValueError("campaign version and locales must be valid")
    root = queue_root.resolve()
    registered_new = _registered_article_ids_by_mode(root, "create", publisher_state_root=state_root)
    registered_rewrite = _registered_rewrite_article_ids_for_campaign(root, campaign_version)
    queued_translations = _translation_identities_in_queue(root, campaign_version)
    matrix_rows = sorted(
        pipeline.build_matrix_backlog(repo_root),
        key=lambda row: str(row.get("id") or ""),
    )
    legacy_records = publisher.legacy_article_records(repo_root)
    legacy_inventory = pipeline._existing_rewrite_inventory(repo_root)
    legacy_ids = {str(record.get("id") or "") for record in legacy_records}
    rewrite_backlog = publisher.summarize_legacy_rewrite_backlog(
        root,
        state_root.resolve(),
        allowed_article_ids=legacy_ids,
        legacy_records=legacy_records,
    )

    items: list[dict[str, str]] = []
    source_candidates: list[tuple[str, str, str]] = []
    excluded_new = 0
    for row in matrix_rows:
        article_id = str(row.get("id") or "")
        if not article_id or article_id in registered_new:
            excluded_new += 1
            continue
        source_candidates.append(("matrix", article_id, "new"))
        items.append(
            {
                "source_kind": "matrix",
                "article_id": article_id,
                "locale": "zh-TW",
                "campaign_version": campaign_version,
                "work_id": _campaign_work_id("matrix", article_id, "zh-TW", campaign_version),
                "lane": "new",
                "reason": "matrix_backlog_unpublished_and_unregistered",
            }
        )

    excluded_rewrite = 0
    for record in legacy_records:
        article_id = str(record.get("id") or "")
        if not article_id or article_id in registered_rewrite or article_id not in legacy_inventory:
            excluded_rewrite += 1
            continue
        source_candidates.append(("legacy", article_id, "rewrite"))
        items.append(
            {
                "source_kind": "legacy",
                "article_id": article_id,
                "locale": "zh-TW",
                "campaign_version": campaign_version,
                "work_id": _campaign_work_id("legacy", article_id, "zh-TW", campaign_version),
                "lane": "rewrite",
                "reason": "legacy_inventory_unregistered",
            }
        )

    excluded_i18n = 0
    for source_kind, article_id, source_lane in source_candidates:
        lane = "i18n-new" if source_lane == "new" else "i18n-rewrite"
        for locale in selected_locales:
            if (article_id, locale) in queued_translations:
                excluded_i18n += 1
                continue
            items.append(
                {
                    "source_kind": source_kind,
                    "article_id": article_id,
                    "locale": locale,
                    "campaign_version": campaign_version,
                    "work_id": _campaign_work_id(source_kind, article_id, locale, campaign_version),
                    "lane": lane,
                    "reason": "derived_from_source_publication_candidate",
                }
            )

    lane_order = {lane: index for index, lane in enumerate(CONTENT_LANES)}
    items.sort(key=lambda item: (lane_order[item["lane"]], item["source_kind"], item["article_id"], item["locale"], item["work_id"]))
    work_ids = [item["work_id"] for item in items]
    if len(work_ids) != len(set(work_ids)):
        raise ValueError("campaign work identities must be unique")
    return {
        "schema_version": 1,
        "campaign_version": campaign_version,
        "lanes": list(CONTENT_LANES),
        "items": items,
        "summary": {
            "counts": {lane: sum(item["lane"] == lane for item in items) for lane in CONTENT_LANES},
            "excluded": {
                "new_registered": excluded_new,
                "rewrite_registered_or_unavailable": excluded_rewrite,
                "i18n_existing_queue": excluded_i18n,
            },
            "rewrite_backlog": {
                key: rewrite_backlog.get(key, 0)
                for key in ("released", "active_or_incomplete", "unattempted")
            },
        },
    }


def _campaign_editorial_work_item(work_item: object) -> dict[str, str]:
    """驗證 APF workset 的可執行新文／重寫 item，不自行補值。"""
    required = {
        "source_kind", "article_id", "locale", "campaign_version", "work_id", "lane", "reason",
    }
    if not isinstance(work_item, dict) or set(work_item) != required:
        raise ValueError("campaign work item schema is invalid")
    item = {key: value for key, value in work_item.items() if isinstance(value, str)}
    if len(item) != len(required) or any(not value.strip() for value in item.values()):
        raise ValueError("campaign work item fields must be non-empty strings")
    expected_lane = {"matrix": "new", "legacy": "rewrite"}.get(item["source_kind"])
    if expected_lane != item["lane"] or item["locale"] != "zh-TW":
        raise ValueError("campaign work item is not a supported editorial lane")
    if item["work_id"] != _campaign_work_id(
        item["source_kind"], item["article_id"], item["locale"], item["campaign_version"]
    ):
        raise ValueError("campaign work identity differs from source contract")
    return item


def _editorial_candidate_id(candidate: dict[str, Any]) -> str:
    articles = candidate.get("articles")
    if not isinstance(articles, list) or len(articles) != 1 or not isinstance(articles[0], dict):
        raise ValueError("legacy candidate must contain exactly one article")
    value = articles[0].get("id", articles[0].get("article_id"))
    if not isinstance(value, str) or not value:
        raise ValueError("legacy candidate article identity is invalid")
    return value


def _read_editorial_artifact(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"editorial artifact is unreadable: {path.name}") from error
    if not isinstance(value, dict):
        raise ValueError(f"editorial artifact is invalid: {path.name}")
    return value


def execute_campaign_editorial_work_item(
    work_item: object,
    run_dir: Path,
    *,
    brief_factory: EditorialFactory,
    writer: EditorialWriter,
    reviewer: EditorialReviewer,
) -> dict[str, Any]:
    """把單一 APF work item 推進至既有 Publisher 相容、無 side effect 的邊界。"""
    item = _campaign_editorial_work_item(work_item)
    root = run_dir / "editorial-vnext"
    root.mkdir(parents=True, exist_ok=True)
    brief_path = root / "article-brief-v2.json"
    candidate_path = root / "legacy-candidate.json"
    review_path = root / "legacy-review.json"
    manifest_path = root / "editorial-manifest-v1.json"

    if brief_path.exists():
        brief = editorial_contracts.validate_article_brief(_read_editorial_artifact(brief_path))
    else:
        brief = editorial_contracts.validate_article_brief(brief_factory(dict(item)))
        atomic_write_json(brief_path, brief)
    identity = brief.get("article_identity")
    if not isinstance(identity, dict) or identity.get("id") != item["article_id"]:
        raise ValueError("article brief identity differs from campaign work item")

    expected_mode = "create" if item["lane"] == "new" else "rewrite_existing_body"
    if candidate_path.exists():
        candidate = _read_editorial_artifact(candidate_path)
    else:
        candidate = writer(brief)
    pipeline.validate_candidate(candidate)
    if candidate.get("run_id") != brief["run_id"] or candidate.get("mode") != expected_mode:
        raise ValueError("legacy candidate run identity or mode differs from article brief")
    if _editorial_candidate_id(candidate) != item["article_id"]:
        raise ValueError("legacy candidate identity differs from campaign work item")
    if not candidate_path.exists():
        atomic_write_json(candidate_path, candidate)

    if review_path.exists():
        review = _read_editorial_artifact(review_path)
    else:
        review = reviewer(brief, candidate)
    pipeline.validate_review(review, candidate["articles"])
    if review.get("run_id") != brief["run_id"]:
        raise ValueError("legacy review run identity differs from article brief")
    if any(
        item.get("verdict") != "APPROVE" or item.get("hard_failure") is True or item.get("findings")
        for item in review["articles"]
    ):
        raise ValueError("reviewer reported blocking findings")
    if not review_path.exists():
        atomic_write_json(review_path, review)

    manifest = {
        "version": "EditorialManifestV1",
        "orchestration_mode": editorial_contracts.MANIFEST_ORCHESTRATION_MODE,
        "run_id": brief["run_id"],
        "article_identity": identity,
        "brief_sha256": editorial_contracts.artifact_sha256(brief),
        "selected_stages": [],
        "artifacts": {"brief": brief, "campaign_work": item, "legacy_review": review},
        "artifact_sha256": {
            "brief": editorial_contracts.artifact_sha256(brief),
            "campaign_work": editorial_contracts.artifact_sha256(item),
            "legacy_review": editorial_contracts.artifact_sha256(review),
        },
        "final_candidate_sha256": editorial_contracts.artifact_sha256(candidate),
        "legacy_candidate": candidate,
        "legacy_candidate_sha256": editorial_contracts.artifact_sha256(candidate),
    }
    report = editorial_contracts.validate_manifest(manifest)
    if report["blocking"]:
        raise ValueError("editorial manifest is blocked: " + editorial_contracts.stable_json_summary(report))
    atomic_write_json(manifest_path, manifest)
    return {
        "work_id": item["work_id"],
        "lane": item["lane"],
        "run_id": brief["run_id"],
        "run_dir": str(run_dir.resolve()),
        "article_identity": identity,
        "candidate": candidate,
        "review": review,
        "manifest": manifest,
        "candidate_sha256": editorial_contracts.artifact_sha256(candidate),
        "review_sha256": editorial_contracts.artifact_sha256(review),
    }


def execute_campaign_editorial_workset(
    workset: object,
    run_root: Path,
    *,
    brief_factory: EditorialFactory,
    writer: EditorialWriter,
    reviewer: EditorialReviewer,
    max_items: int = 2,
) -> dict[str, Any]:
    """一次 bounded 執行 APF workset 的 new 與 rewrite，拒絕不完整輸入。"""
    if (
        not isinstance(workset, dict)
        or set(workset) != {"schema_version", "campaign_version", "lanes", "items", "summary"}
        or workset.get("schema_version") != 1
        or not isinstance(workset.get("items"), list)
        or type(max_items) is not int
        or max_items != 2
    ):
        raise ValueError("campaign editorial workset is invalid")
    selected: dict[str, dict[str, str]] = {}
    for raw_item in workset["items"]:
        item = _campaign_editorial_work_item(raw_item)
        if item["lane"] not in {"new", "rewrite"}:
            continue
        if item["lane"] in selected:
            continue
        selected[item["lane"]] = item
    if set(selected) != {"new", "rewrite"}:
        raise ValueError("campaign editorial workset must contain one new and one rewrite item")
    results = [
        execute_campaign_editorial_work_item(
            selected[lane],
            run_root / selected[lane]["work_id"],
            brief_factory=brief_factory,
            writer=writer,
            reviewer=reviewer,
        )
        for lane in ("new", "rewrite")
    ]
    return {
        "campaign_version": workset["campaign_version"],
        "work_ids": [result["work_id"] for result in results],
        "runs": results,
    }


def _preflight_campaign_editorial_handoffs(
    campaign_result: object,
    *,
    rewrite_briefs: Mapping[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """完整驗證 APF 雙 lane handoff，不配置或寫入 runtime state。"""
    if not isinstance(campaign_result, dict) or not isinstance(campaign_result.get("runs"), list):
        raise ValueError("campaign editorial result is invalid")
    prepared: list[dict[str, Any]] = []
    by_lane: dict[str, dict[str, Any]] = {}
    for result in campaign_result["runs"]:
        if not isinstance(result, dict):
            raise ValueError("campaign editorial run is invalid")
        lane = result.get("lane")
        if lane not in {"new", "rewrite"} or lane in by_lane:
            raise ValueError("campaign editorial lanes must be unique new and rewrite")
        candidate = result.get("candidate")
        review = result.get("review")
        manifest = result.get("manifest")
        identity = result.get("article_identity")
        run_id = result.get("run_id")
        work_id = result.get("work_id")
        run_dir = result.get("run_dir")
        if not all(isinstance(value, str) and value for value in (run_id, work_id, run_dir)):
            raise ValueError("campaign editorial handoff identity is invalid")
        if not isinstance(candidate, dict) or not isinstance(review, dict) or not isinstance(manifest, dict):
            raise ValueError("campaign editorial handoff artifacts are invalid")
        report = editorial_contracts.validate_manifest(manifest)
        if report["blocking"]:
            raise ValueError("campaign editorial manifest is blocked: " + editorial_contracts.stable_json_summary(report))
        if (
            result.get("candidate_sha256") != editorial_contracts.artifact_sha256(candidate)
            or manifest.get("legacy_candidate") != candidate
            or manifest.get("legacy_candidate_sha256") != editorial_contracts.artifact_sha256(candidate)
        ):
            raise ValueError("campaign candidate SHA drift")
        legacy_review = manifest.get("artifacts", {}).get("legacy_review") if isinstance(manifest.get("artifacts"), dict) else None
        if result.get("review_sha256") != editorial_contracts.artifact_sha256(review) or legacy_review != review:
            raise ValueError("campaign review SHA drift")
        pipeline.validate_candidate(candidate)
        pipeline.validate_review(review, candidate["articles"])
        article = candidate["articles"][0]
        article_id = str(article.get("id") or article.get("article_id") or "")
        if not isinstance(identity, dict) or identity.get("id") != article_id:
            raise ValueError("campaign article identity drift")
        artifacts = manifest.get("artifacts")
        campaign_work = artifacts.get("campaign_work") if isinstance(artifacts, dict) else None
        try:
            manifest_work = _campaign_editorial_work_item(campaign_work)
        except ValueError as error:
            raise ValueError("campaign work identity drift") from error
        if (
            manifest_work["work_id"] != work_id
            or manifest_work["lane"] != lane
            or manifest_work["article_id"] != article_id
        ):
            raise ValueError("campaign work identity drift")
        expected_mode = "create" if lane == "new" else "rewrite_existing_body"
        if candidate.get("run_id") != run_id or candidate.get("mode") != expected_mode:
            raise ValueError("campaign candidate run identity drift")
        if lane == "rewrite":
            brief = rewrite_briefs.get(run_id)
            if not isinstance(brief, dict):
                raise ValueError("rewrite publisher brief is required")
            pipeline.validate_rewrite_brief(brief)
            if brief.get("run_id") != run_id or brief["articles"][0].get("article_id") != article_id:
                raise ValueError("rewrite publisher brief identity drift")
        else:
            brief = {"schema_version": 1, "run_id": run_id, "mode": "create", "articles": []}
        prepared.append(
            {
                "lane": lane,
                "run_id": run_id,
                "work_id": work_id,
                "article_id": article_id,
                "run_dir": run_dir,
                "brief": brief,
                "candidate": candidate,
                "review": review,
                "candidate_sha256": result["candidate_sha256"],
                "review_sha256": result["review_sha256"],
            }
        )
        by_lane[lane] = {"run_id": run_id, "article_id": article_id}
    if set(by_lane) != {"new", "rewrite"}:
        raise ValueError("campaign editorial result must contain new and rewrite")
    return prepared, by_lane


def replay_campaign_editorial_workset_through_publisher(
    campaign_result: object,
    queue_root: Path,
    state_root: Path,
    *,
    rewrite_briefs: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """把已驗證 APF 結果重放至既有 Publisher collector，不發布。"""
    prepared, by_lane = _preflight_campaign_editorial_handoffs(
        campaign_result,
        rewrite_briefs=rewrite_briefs,
    )
    for item in prepared:
        handoff_dir = Path(str(item["run_dir"])) / "publisher-dry-run"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(handoff_dir / "brief.json", item["brief"])
        atomic_write_json(handoff_dir / "candidate.json", item["candidate"])
        atomic_write_json(handoff_dir / "review.json", item["review"])
        atomic_write_json(
            _state_path(str(item["run_id"]), queue_root.resolve()),
            {
                "schema_version": 1,
                "run_id": item["run_id"],
                "run_dir": str(handoff_dir.resolve()),
                "status": "complete",
                "result": {
                    "status": "complete",
                    "run_id": item["run_id"],
                    "candidate": str((handoff_dir / "candidate.json").resolve()),
                    "campaign_work_id": item["work_id"],
                    "candidate_sha256": item["candidate_sha256"],
                    "review_sha256": item["review_sha256"],
                },
            },
        )
    new_ready = publisher.collect_ready_runs(
        queue_root,
        state_root,
        exact_run_ids=[by_lane["new"]["run_id"]],
    )
    rewrite_ready = publisher.collect_ready_rewrite_runs(
        queue_root,
        state_root,
        allowed_article_ids={by_lane["rewrite"]["article_id"]},
        exact_run_ids=[by_lane["rewrite"]["run_id"]],
    )
    if [state["run_id"] for state, _candidate, _review in new_ready] != [by_lane["new"]["run_id"]]:
        raise ValueError("publisher rejected campaign new handoff")
    if [state["run_id"] for state, _candidate, _review, _brief in rewrite_ready] != [by_lane["rewrite"]["run_id"]]:
        raise ValueError("publisher rejected campaign rewrite handoff")
    return {
        "status": "dry-run",
        "published": 0,
        "new_run_id": by_lane["new"]["run_id"],
        "rewrite_run_id": by_lane["rewrite"]["run_id"],
    }


def _campaign_translation_source(item: Mapping[str, Any]) -> dict[str, Any]:
    """把已驗證 Publisher handoff 正規化為 multilingual source contract。"""
    article = item["candidate"]["articles"][0]
    if item["lane"] == "new":
        metadata = article
    else:
        metadata = item["brief"]["articles"][0]["immutable_fields"]
    policy = article.get("publicationPolicy")
    canonical = policy.get("canonical") if isinstance(policy, dict) else None
    path = urlsplit(str(canonical or "")).path
    source = {
        "article_id": item["article_id"],
        "canonical_path": path,
        "title": metadata.get("title"),
        "description": metadata.get("description"),
        "answer": metadata.get("answer"),
        "tags": metadata.get("tags"),
        "faq": metadata.get("faq"),
        "bodySections": article.get("bodySections"),
        "publication_policy": multilingual.source_publication_policy(policy),
    }
    return multilingual.validate_source_contract(source)


def _campaign_translation_brief(
    item: Mapping[str, Any],
    source: dict[str, Any],
    locale: str,
) -> dict[str, Any]:
    run_id = multilingual.translation_run_id(
        str(item["run_id"]),
        str(item["article_id"]),
        locale,
    )
    brief = {
        "schema_version": multilingual.SCHEMA_VERSION,
        "run_id": run_id,
        "mode": "translate_existing",
        "articles": [
            {
                "translation_id": f"{item['article_id']}:{locale}",
                "locale": locale,
                "source_article_id": item["article_id"],
                "source_path": source["canonical_path"],
                "source_sha256": multilingual.source_sha256(source),
                "source": source,
            }
        ],
    }
    multilingual.validate_translation_brief(brief)
    return brief


def _preflight_translation_registration(
    queue_root: Path,
    brief: dict[str, Any],
) -> tuple[dict[str, Any] | None, Path]:
    run_id = str(brief["run_id"])
    run_dir = (queue_root / "translation-runs" / run_id).resolve()
    state_path = _state_path(run_id, queue_root)
    if state_path.exists() != run_dir.exists():
        raise ValueError("translation registration is incomplete")
    if not state_path.exists():
        return None, run_dir
    state = _read_editorial_artifact(state_path)
    if (
        state.get("run_id") != run_id
        or state.get("run_dir") != str(run_dir)
        or state.get("status") not in {"active", "complete"}
    ):
        raise ValueError("translation run identity collision")
    existing_brief = multilingual.read_translation_brief_payload(run_dir / "brief.json")
    multilingual.validate_translation_brief(existing_brief)
    if existing_brief != brief:
        raise ValueError("registered translation run source, locale, or identity drift")
    if state["status"] == "complete":
        candidate = _read_editorial_artifact(run_dir / "candidate.json")
        review = _read_editorial_artifact(run_dir / "review.json")
        multilingual.validate_translation_candidate(brief, candidate)
        pipeline.validate_review(review, candidate["articles"])
        result = state.get("result")
        if (
            not isinstance(result, dict)
            or result.get("candidate_sha256")
            != editorial_contracts.artifact_sha256(candidate)
            or result.get("review_sha256")
            != editorial_contracts.artifact_sha256(review)
        ):
            raise ValueError("registered translation candidate or review SHA drift")
    return state, run_dir


def _validate_staged_translation(
    brief: dict[str, Any],
    candidate: dict[str, Any],
    review: dict[str, Any],
) -> tuple[str, str]:
    multilingual.validate_translation_brief(brief)
    multilingual.validate_translation_candidate(brief, candidate)
    pipeline.validate_review(review, candidate["articles"])
    if review.get("run_id") != brief["run_id"]:
        raise ValueError("translation review identity drift")
    if any(
        item.get("verdict") != "APPROVE"
        or item.get("hard_failure") is True
        or item.get("findings")
        for item in review["articles"]
    ):
        raise ValueError("translation reviewer reported blocking findings")
    findings = multilingual.translation_findings(brief, candidate["articles"])
    if findings:
        raise ValueError("translation deterministic validation failed")
    return (
        editorial_contracts.artifact_sha256(candidate),
        editorial_contracts.artifact_sha256(review),
    )


@contextmanager
def _campaign_translation_source_snapshot(
    sources: Mapping[str, dict[str, Any]],
) -> Iterator[None]:
    """讓既有 Publisher collector 對 APF 尚未發布的 source snapshot 驗證。"""
    original = multilingual.load_source_article

    def load_snapshot(_repo_root: Path, article_id: str) -> dict[str, Any]:
        source = sources.get(article_id)
        if source is None:
            raise ValueError("campaign translation source is not registered")
        return source

    multilingual.load_source_article = load_snapshot
    try:
        yield
    finally:
        multilingual.load_source_article = original


def replay_campaign_editorial_workset_through_translation(
    repo_root: Path,
    campaign_result: object,
    queue_root: Path,
    state_root: Path,
    client: pipeline.GeminiClient,
    *,
    rewrite_briefs: Mapping[str, dict[str, Any]],
    locale: str = "ja",
    max_repairs: int = 2,
) -> dict[str, Any]:
    """把 APF new／rewrite 原子送入單一 locale translation dry-run。"""
    if locale not in multilingual.SUPPORTED_LOCALES:
        raise ValueError("campaign translation locale is unsupported")
    prepared, _by_lane = _preflight_campaign_editorial_handoffs(
        campaign_result,
        rewrite_briefs=rewrite_briefs,
    )
    sources = {
        str(item["article_id"]): _campaign_translation_source(item)
        for item in prepared
    }
    plans = []
    for item in prepared:
        source = sources[str(item["article_id"])]
        brief = _campaign_translation_brief(item, source, locale)
        state, run_dir = _preflight_translation_registration(queue_root, brief)
        plans.append(
            {
                "item": item,
                "brief": brief,
                "state": state,
                "run_dir": run_dir,
                "lane": "i18n-new" if item["lane"] == "new" else "i18n-rewrite",
            }
        )
    if {plan["lane"] for plan in plans} != {"i18n-new", "i18n-rewrite"}:
        raise ValueError("campaign translation must contain new and rewrite lanes")

    with tempfile.TemporaryDirectory(prefix="pantheon-apf-003-") as temporary:
        staging_root = Path(temporary)
        for plan in plans:
            staged_dir = staging_root / str(plan["brief"]["run_id"])
            if plan["state"] is None:
                atomic_write_json(staged_dir / "brief.json", plan["brief"])
            else:
                shutil.copytree(plan["run_dir"], staged_dir)
            if plan["state"] is not None and plan["state"]["status"] == "complete":
                candidate = _read_editorial_artifact(staged_dir / "candidate.json")
                review = _read_editorial_artifact(staged_dir / "review.json")
            else:
                candidate, review = multilingual.run_writer_reviewer(
                    staged_dir,
                    client,
                    max_repairs=max_repairs,
                )
            candidate_sha, review_sha = _validate_staged_translation(
                plan["brief"],
                candidate,
                review,
            )
            plan.update(
                {
                    "staged_dir": staged_dir,
                    "candidate_sha256": candidate_sha,
                    "review_sha256": review_sha,
                }
            )

        source_loader = lambda _root, article_id: sources[article_id]
        for plan in plans:
            item = plan["item"]
            records = multilingual.enqueue_article_translations(
                repo_root,
                queue_root,
                source_run_id=str(item["run_id"]),
                article_id=str(item["article_id"]),
                locales=[locale],
                lane=str(plan["lane"]),
                source_loader=source_loader,
                publisher_state_root=state_root,
            )
            if [record["run_id"] for record in records] != [plan["brief"]["run_id"]]:
                raise ValueError("translation enqueue identity drift")
            if plan["state"] is not None and plan["state"]["status"] == "complete":
                continue
            shutil.copytree(plan["staged_dir"], plan["run_dir"], dirs_exist_ok=True)
            state = _read_editorial_artifact(_state_path(plan["brief"]["run_id"], queue_root))
            state.update(
                {
                    "status": "complete",
                    "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "result": {
                        "status": "complete",
                        "run_id": plan["brief"]["run_id"],
                        "candidate": str((plan["run_dir"] / "candidate.json").resolve()),
                        "candidate_sha256": plan["candidate_sha256"],
                        "review_sha256": plan["review_sha256"],
                        "source_run_id": item["run_id"],
                        "source_article_id": item["article_id"],
                        "locale": locale,
                        "lane": plan["lane"],
                    },
                }
            )
            atomic_write_json(_state_path(plan["brief"]["run_id"], queue_root), state)

    run_ids = [str(plan["brief"]["run_id"]) for plan in plans]
    with _campaign_translation_source_snapshot(sources):
        ready = publisher.collect_ready_translation_runs(
            repo_root,
            queue_root,
            state_root,
            exact_run_ids=run_ids,
        )
    ready_by_id = {str(state["run_id"]): (brief, candidate, review) for state, brief, candidate, review in ready}
    if set(ready_by_id) != set(run_ids):
        raise ValueError("publisher rejected campaign translation handoff")
    return {
        "status": "dry-run",
        "published": 0,
        "locale": locale,
        "translation_runs": [
            {
                "lane": plan["lane"],
                "source_run_id": plan["item"]["run_id"],
                "source_article_id": plan["item"]["article_id"],
                "source_sha256": plan["brief"]["articles"][0]["source_sha256"],
                "translation_run_id": plan["brief"]["run_id"],
                "translation_article_id": plan["brief"]["articles"][0]["translation_id"],
                "translation_sha256": plan["candidate_sha256"],
                "review_sha256": plan["review_sha256"],
            }
            for plan in plans
        ],
    }


def _private_campaign_e2e_workset(workset: object, locale: str) -> dict[str, Any]:
    """驗證 CHECKPOINT-A 固定四 lane 私有 workset，先拒絕超量。"""
    if (
        not isinstance(workset, dict)
        or set(workset) != {"schema_version", "campaign_version", "lanes", "items", "summary"}
        or workset.get("schema_version") != 1
        or not isinstance(workset.get("items"), list)
        or workset.get("lanes") != list(CONTENT_LANES)
        or locale != "ja"
    ):
        raise ValueError("private campaign workset is invalid")
    items = workset["items"]
    editorial_count = sum(
        isinstance(item, dict) and item.get("lane") in {"new", "rewrite"}
        for item in items
    )
    translation_count = sum(
        isinstance(item, dict) and item.get("lane") in {"i18n-new", "i18n-rewrite"}
        for item in items
    )
    if editorial_count > 2:
        raise ValueError("private campaign capacity exceeds two editorial work items")
    if translation_count > 2:
        raise ValueError("private campaign capacity exceeds two translation work items")
    if len(items) != 4:
        raise ValueError("private campaign capacity requires exactly four work items")

    by_lane: dict[str, dict[str, str]] = {}
    for raw_item in items:
        if not isinstance(raw_item, dict):
            raise ValueError("private campaign work item is invalid")
        lane = raw_item.get("lane")
        if lane in {"new", "rewrite"}:
            item = _campaign_editorial_work_item(raw_item)
        elif lane in {"i18n-new", "i18n-rewrite"}:
            expected_source = "matrix" if lane == "i18n-new" else "legacy"
            expected_id = _campaign_work_id(
                expected_source,
                str(raw_item.get("article_id") or ""),
                locale,
                str(workset["campaign_version"]),
            )
            item = {key: value for key, value in raw_item.items() if isinstance(value, str)}
            if (
                len(item) != 7
                or set(item) != {"source_kind", "article_id", "locale", "campaign_version", "work_id", "lane", "reason"}
                or any(not value.strip() for value in item.values())
                or item["source_kind"] != expected_source
                or item["locale"] != locale
                or item["campaign_version"] != workset["campaign_version"]
                or item["work_id"] != expected_id
            ):
                raise ValueError("private campaign translation work item is invalid")
        else:
            raise ValueError("private campaign lane is invalid")
        if lane in by_lane:
            raise ValueError("private campaign lane is duplicated")
        by_lane[str(lane)] = item
    if set(by_lane) != set(CONTENT_LANES):
        raise ValueError("private campaign must contain four lanes")
    for editorial_lane, translation_lane in (("new", "i18n-new"), ("rewrite", "i18n-rewrite")):
        editorial = by_lane[editorial_lane]
        translation = by_lane[translation_lane]
        if editorial["article_id"] != translation["article_id"]:
            raise ValueError("private campaign translation source identity drift")
    return {
        "schema_version": 1,
        "campaign_version": workset["campaign_version"],
        "lanes": ["new", "rewrite"],
        "items": [by_lane["new"], by_lane["rewrite"]],
        "summary": workset["summary"],
    }


def _select_private_campaign_e2e_workset(workset: object, locale: str) -> dict[str, Any]:
    """從 APF-001 完整 workset 穩定挑選 CHECKPOINT-A 的四個 lane。"""
    if not isinstance(workset, dict) or not isinstance(workset.get("items"), list):
        raise ValueError("private campaign source workset is invalid")
    selected: dict[str, dict[str, Any]] = {}
    for lane in ("new", "rewrite"):
        candidates = [
            item
            for item in workset["items"]
            if isinstance(item, dict) and item.get("lane") == lane
        ]
        if not candidates:
            raise ValueError("private campaign source workset is missing editorial lane")
        selected[lane] = candidates[0]
        translation_lane = f"i18n-{lane}"
        translations = [
            item
            for item in workset["items"]
            if (
                isinstance(item, dict)
                and item.get("lane") == translation_lane
                and item.get("locale") == locale
                and item.get("article_id") == selected[lane].get("article_id")
            )
        ]
        if len(translations) != 1:
            raise ValueError("private campaign source workset has invalid translation selection")
        selected[translation_lane] = translations[0]
    return _private_campaign_e2e_workset(
        {**workset, "items": [selected[lane] for lane in CONTENT_LANES]},
        locale,
    )


def _rebase_private_campaign_state_paths(
    queue_root: Path,
    replacements: Iterable[tuple[Path, Path]],
) -> None:
    """只在私有 staging 與 receipt 間搬移時更新既有 run_dir 路徑。"""
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        state = _read_editorial_artifact(path)
        changed = False
        for container, key in ((state, "run_dir"), (state.get("result"), "candidate")):
            if not isinstance(container, dict) or not isinstance(container.get(key), str):
                continue
            value = container[key]
            for source, target in replacements:
                source_text = str(source.resolve())
                if value == source_text or value.startswith(source_text + os.sep):
                    container[key] = str(target.resolve()) + value[len(source_text):]
                    changed = True
                    break
        if changed:
            atomic_write_json(path, state)


def execute_private_campaign_e2e(
    repo_root: Path,
    run_root: Path,
    queue_root: Path,
    state_root: Path,
    client: pipeline.GeminiClient,
    *,
    campaign_version: str,
    brief_factory: EditorialFactory,
    writer: EditorialWriter,
    reviewer: EditorialReviewer,
    rewrite_brief_factory: Callable[[dict[str, Any]], dict[str, Any]],
    locale: str = "ja",
    max_repairs: int = 0,
) -> dict[str, Any]:
    """在可丟棄 staging 內串接四 lane，全部驗證後才保留私有 receipt。"""
    workset = build_campaign_dry_run_workset(
        repo_root,
        queue_root,
        state_root,
        campaign_version=campaign_version,
        locales=(locale,),
    )
    editorial_workset = _select_private_campaign_e2e_workset(workset, locale)
    with tempfile.TemporaryDirectory(prefix="pantheon-checkpoint-a-") as temporary:
        staging = Path(temporary)
        staged_runs = staging / "runs"
        staged_queue = staging / "queue"
        staged_state = staging / "publisher-state"
        for source, target in ((run_root, staged_runs), (queue_root, staged_queue), (state_root, staged_state)):
            if source.exists():
                shutil.copytree(source, target)
        _rebase_private_campaign_state_paths(
            staged_queue,
            ((run_root, staged_runs), (queue_root, staged_queue)),
        )
        editorial = execute_campaign_editorial_workset(
            editorial_workset,
            staged_runs,
            brief_factory=brief_factory,
            writer=writer,
            reviewer=reviewer,
        )
        rewrite_briefs = {
            str(run["run_id"]): rewrite_brief_factory(run["candidate"])
            for run in editorial["runs"]
            if run["lane"] == "rewrite"
        }
        publisher_receipt = replay_campaign_editorial_workset_through_publisher(
            editorial,
            staged_queue,
            staged_state,
            rewrite_briefs=rewrite_briefs,
        )
        translation_receipt = replay_campaign_editorial_workset_through_translation(
            repo_root,
            editorial,
            staged_queue,
            staged_state,
            client,
            rewrite_briefs=rewrite_briefs,
            locale=locale,
            max_repairs=max_repairs,
        )
        _rebase_private_campaign_state_paths(
            staged_queue,
            ((staged_runs, run_root), (staged_queue, queue_root)),
        )
        for source, target in ((staged_runs, run_root), (staged_queue, queue_root), (staged_state, state_root)):
            if source.exists():
                shutil.copytree(source, target, dirs_exist_ok=True)
    for run in editorial["runs"]:
        run["run_dir"] = str((run_root / str(run["work_id"])).resolve())
    return {
        "status": "dry-run",
        "published": 0,
        "campaign_version": editorial["campaign_version"],
        "lanes": list(CONTENT_LANES),
        "editorial_runs": editorial["runs"],
        "publisher": publisher_receipt,
        "translation": translation_receipt,
    }


APF_CREATE_RUN_ADAPTER_LANES = ("new", "rewrite", "i18n-new", "i18n-rewrite")
APF_CREATE_RUN_ADAPTER_SOURCE_LANES = ("new", "rewrite")
APF_CREATE_RUN_ADAPTER_TRANSLATION_LANES = ("i18n-new", "i18n-rewrite")
APF_CREATE_RUN_ADAPTER_TUPLE_KEYS = frozenset(
    {"lane", "work_id", "article_id", "locale"}
)
APF_CREATE_RUN_ADAPTER_FORBIDDEN_CALLER_KEYS = frozenset(
    {"run_id", "status", "verdict", "ready"}
)


def _create_run_adapter_digest(payload: object) -> str:
    return _coordinator_receipt_digest(payload)


def _create_run_adapter_root(path: Path, label: str) -> Path:
    root = Path(path)
    if not root.is_absolute():
        raise ValueError(f"{label} root must be absolute")
    try:
        resolved = root.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"{label} root is invalid") from error
    if root.exists() and root.is_symlink():
        raise ValueError(f"{label} root must not be a symlink")
    return resolved


def _create_run_adapter_roots(
    *,
    run_root: Path,
    queue_root: Path,
    state_root: Path,
) -> tuple[Path, Path, Path]:
    roots = (
        ("run", _create_run_adapter_root(run_root, "run")),
        ("queue", _create_run_adapter_root(queue_root, "queue")),
        ("state", _create_run_adapter_root(state_root, "state")),
    )
    for left_index, (left_label, left) in enumerate(roots):
        for right_label, right in roots[left_index + 1 :]:
            if left == right or left.is_relative_to(right) or right.is_relative_to(left):
                raise ValueError(f"{left_label}/{right_label}: roots must not overlap")
    return roots[0][1], roots[1][1], roots[2][1]


def _create_run_adapter_required_string(value: object, label: str) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise ValueError(f"{label} is required")
    return value


def _create_run_adapter_sha(value: object, label: str) -> str:
    digest = _create_run_adapter_required_string(value, label)
    if SHA256_PATTERN.fullmatch(digest) is None:
        display = label.replace("_", " ")
        raise ValueError(f"{display} must be a sha256 digest")
    return digest


def _create_run_adapter_work_item(
    raw_item: object,
    *,
    campaign_version: str,
) -> dict[str, str]:
    if not isinstance(raw_item, dict):
        raise ValueError("create-run adapter work item is invalid")
    if APF_CREATE_RUN_ADAPTER_FORBIDDEN_CALLER_KEYS.intersection(raw_item):
        raise ValueError("caller-supplied run identity or status is not accepted")
    lane = raw_item.get("lane")
    if lane in APF_CREATE_RUN_ADAPTER_SOURCE_LANES:
        item = _campaign_editorial_work_item(raw_item)
    elif lane in APF_CREATE_RUN_ADAPTER_TRANSLATION_LANES:
        expected_source_kind = "matrix" if lane == "i18n-new" else "legacy"
        required = {
            "source_kind",
            "article_id",
            "locale",
            "campaign_version",
            "work_id",
            "lane",
            "reason",
        }
        if set(raw_item) != required:
            raise ValueError("create-run adapter translation work item is invalid")
        item = {
            key: _create_run_adapter_required_string(raw_item.get(key), key)
            for key in required
        }
        if (
            item["source_kind"] != expected_source_kind
            or item["campaign_version"] != campaign_version
            or item["locale"] == "zh-TW"
            or item["locale"] not in multilingual.SUPPORTED_LOCALES
            or item["work_id"]
            != _campaign_work_id(
                item["source_kind"],
                item["article_id"],
                item["locale"],
                campaign_version,
            )
        ):
            raise ValueError("create-run adapter translation work item is invalid")
    else:
        raise ValueError("create-run adapter lane is invalid")
    if item["campaign_version"] != campaign_version:
        raise ValueError("create-run adapter campaign version drift")
    return item


def _create_run_adapter_exact_tuples(
    exact_tuples: Iterable[Mapping[str, str]],
) -> dict[str, dict[str, str]]:
    if isinstance(exact_tuples, (str, bytes)):
        raise ValueError("create-run adapter exact tuples must be a collection")
    by_lane: dict[str, dict[str, str]] = {}
    count = 0
    for raw_tuple in exact_tuples:
        count += 1
        if not isinstance(raw_tuple, Mapping):
            raise ValueError("create-run adapter exact tuple is invalid")
        if APF_CREATE_RUN_ADAPTER_FORBIDDEN_CALLER_KEYS.intersection(raw_tuple):
            raise ValueError("caller-supplied run identity or status is not accepted")
        if set(raw_tuple) != APF_CREATE_RUN_ADAPTER_TUPLE_KEYS:
            raise ValueError("create-run adapter exact tuple fields are strict")
        item = {
            key: _create_run_adapter_required_string(raw_tuple.get(key), key)
            for key in APF_CREATE_RUN_ADAPTER_TUPLE_KEYS
        }
        lane = item["lane"]
        if lane in by_lane:
            raise ValueError("create-run adapter lane is duplicated")
        by_lane[lane] = item
    if count != 4 or set(by_lane) != set(APF_CREATE_RUN_ADAPTER_LANES):
        raise ValueError("create-run adapter requires exactly four lanes")
    return by_lane


def _create_run_adapter_single_exact_tuple(
    exact_tuples: Iterable[Mapping[str, str]],
) -> dict[str, str]:
    if isinstance(exact_tuples, (str, bytes)):
        raise ValueError("create-run adapter exact tuples must be a collection")
    parsed: list[dict[str, str]] = []
    for raw_tuple in exact_tuples:
        if not isinstance(raw_tuple, Mapping):
            raise ValueError("create-run adapter exact tuple is invalid")
        if APF_CREATE_RUN_ADAPTER_FORBIDDEN_CALLER_KEYS.intersection(raw_tuple):
            raise ValueError("caller-supplied run identity or status is not accepted")
        if set(raw_tuple) != APF_CREATE_RUN_ADAPTER_TUPLE_KEYS:
            raise ValueError("create-run adapter exact tuple fields are strict")
        parsed.append(
            {
                key: _create_run_adapter_required_string(raw_tuple.get(key), key)
                for key in APF_CREATE_RUN_ADAPTER_TUPLE_KEYS
            }
        )
    if len(parsed) != 1:
        raise ValueError("single-source create-only adapter requires exactly one exact tuple")
    exact = parsed[0]
    if exact["lane"] not in APF_CREATE_RUN_ADAPTER_SOURCE_LANES:
        raise ValueError("single-source create-only adapter requires a source lane")
    return exact


def _create_run_adapter_source_run_id(item: Mapping[str, str]) -> str:
    canonical = {
        "article_id": item["article_id"],
        "campaign_version": item["campaign_version"],
        "lane": item["lane"],
        "locale": item["locale"],
        "source_kind": item["source_kind"],
        "work_id": item["work_id"],
    }
    return (
        f"apf-create-run-{item['lane']}-"
        f"{_create_run_adapter_digest(canonical)[:24]}"
    )


def _create_run_adapter_plan(
    *,
    repo_root: Path,
    workset: Mapping[str, Any],
    exact_tuples: Iterable[Mapping[str, str]],
    run_root: Path,
    queue_root: Path,
    state_root: Path,
    campaign_version: str,
    workset_sha256: str,
    confirmed_payload_digest: str,
    activation_authorization_digest: str,
    runtime_identity_digest: str,
    actor_identity: str,
    correlation_id: str,
    max_runs: int,
) -> dict[str, Any]:
    campaign_version = _create_run_adapter_required_string(
        campaign_version,
        "campaign_version",
    )
    _create_run_adapter_sha(workset_sha256, "workset_sha256")
    confirmed_payload_digest = _create_run_adapter_sha(
        confirmed_payload_digest,
        "confirmed_payload_digest",
    )
    activation_authorization_digest = _create_run_adapter_sha(
        activation_authorization_digest,
        "activation_authorization_digest",
    )
    runtime_identity_digest = _create_run_adapter_sha(
        runtime_identity_digest,
        "runtime_identity_digest",
    )
    actor_identity = _create_run_adapter_required_string(
        actor_identity,
        "actor_identity",
    )
    correlation_id = _create_run_adapter_required_string(
        correlation_id,
        "correlation_id",
    )
    if max_runs != 1:
        raise ValueError("create-run adapter requires max_runs=1 downstream contract")
    resolved_repo = repo_root.resolve(strict=True)
    resolved_run_root, resolved_queue_root, resolved_state_root = (
        _create_run_adapter_roots(
            run_root=run_root,
            queue_root=queue_root,
            state_root=state_root,
        )
    )
    _validate_formal_runtime(resolved_queue_root, resolved_repo)
    if (
        not isinstance(workset, Mapping)
        or set(workset)
        != {"schema_version", "campaign_version", "lanes", "items", "summary"}
        or workset.get("schema_version") != 1
        or workset.get("lanes") != list(APF_CREATE_RUN_ADAPTER_LANES)
        or not isinstance(workset.get("items"), list)
    ):
        raise ValueError("create-run adapter workset is invalid")
    if workset.get("campaign_version") != campaign_version:
        raise ValueError("create-run adapter campaign version drift")
    if _create_run_adapter_digest(workset) != workset_sha256:
        raise ValueError("create-run adapter workset SHA drift")
    exact_by_lane = _create_run_adapter_exact_tuples(exact_tuples)
    by_lane: dict[str, dict[str, str]] = {}
    for raw_item in workset["items"]:
        item = _create_run_adapter_work_item(
            raw_item,
            campaign_version=campaign_version,
        )
        lane = item["lane"]
        if lane in by_lane:
            raise ValueError("create-run adapter lane is duplicated")
        by_lane[lane] = item
    if set(by_lane) != set(APF_CREATE_RUN_ADAPTER_LANES):
        raise ValueError("create-run adapter requires exactly four lanes")
    for lane, item in by_lane.items():
        exact = exact_by_lane[lane]
        if any(
            exact[key] != item[key]
            for key in ("lane", "work_id", "article_id", "locale")
        ):
            raise ValueError("create-run adapter exact work identity differs")
    translation_locale = by_lane["i18n-new"]["locale"]
    if by_lane["i18n-rewrite"]["locale"] != translation_locale:
        raise ValueError("create-run adapter translation locale drift")
    for source_lane, translation_lane in (
        ("new", "i18n-new"),
        ("rewrite", "i18n-rewrite"),
    ):
        source = by_lane[source_lane]
        translation = by_lane[translation_lane]
        if (
            source["source_kind"] != translation["source_kind"]
            or source["article_id"] != translation["article_id"]
            or source["locale"] != "zh-TW"
        ):
            raise ValueError("create-run adapter translation source pairing drift")

    new_run_id = _create_run_adapter_source_run_id(by_lane["new"])
    rewrite_run_id = _create_run_adapter_source_run_id(by_lane["rewrite"])
    run_records = [
        {
            "lane": "new",
            "run_id": new_run_id,
            "mode": "create",
            "work_id": by_lane["new"]["work_id"],
            "article_id": by_lane["new"]["article_id"],
            "locale": by_lane["new"]["locale"],
            "run_dir": str((resolved_run_root / new_run_id).resolve()),
            "stage": "source",
            "depends_on": [],
        },
        {
            "lane": "rewrite",
            "run_id": rewrite_run_id,
            "mode": "rewrite_existing_body",
            "work_id": by_lane["rewrite"]["work_id"],
            "article_id": by_lane["rewrite"]["article_id"],
            "locale": by_lane["rewrite"]["locale"],
            "run_dir": str((resolved_run_root / rewrite_run_id).resolve()),
            "stage": "source",
            "depends_on": [],
        },
    ]
    translation_records = [
        (
            "i18n-new",
            by_lane["i18n-new"],
            new_run_id,
        ),
        (
            "i18n-rewrite",
            by_lane["i18n-rewrite"],
            rewrite_run_id,
        ),
    ]
    for lane, item, source_run_id in translation_records:
        run_id = multilingual.translation_run_id(
            source_run_id,
            item["article_id"],
            item["locale"],
        )
        run_records.append(
            {
                "lane": lane,
                "run_id": run_id,
                "mode": "translate_existing",
                "work_id": item["work_id"],
                "article_id": item["article_id"],
                "locale": item["locale"],
                "run_dir": str(
                    (resolved_queue_root / "translation-runs" / run_id).resolve()
                ),
                "stage": "pending_dependency",
                "depends_on": [source_run_id],
            }
        )
    plan = {
        "schema_version": 1,
        "entrypoint": "scripts.agy_gemini_coordinator:create_campaign_run_adapter",
        "campaign_version": campaign_version,
        "workset_sha256": workset_sha256,
        "confirmed_payload_digest": confirmed_payload_digest,
        "activation_authorization_digest": activation_authorization_digest,
        "runtime_identity_digest": runtime_identity_digest,
        "actor_identity": actor_identity,
        "correlation_id": correlation_id,
        "downstream_contract": {"max_runs": max_runs},
        "roots": {
            "repo_root": str(resolved_repo),
            "run_root": str(resolved_run_root),
            "queue_root": str(resolved_queue_root),
            "state_root": str(resolved_state_root),
        },
        "runs": run_records,
    }
    plan["plan_digest"] = _create_run_adapter_digest(plan)
    plan["expected_write_set"] = _create_run_adapter_write_set(plan)
    return plan


def _create_single_source_run_adapter_plan(
    *,
    repo_root: Path,
    workset: Mapping[str, Any],
    exact_tuples: Iterable[Mapping[str, str]],
    run_root: Path,
    queue_root: Path,
    state_root: Path,
    campaign_version: str,
    workset_sha256: str,
    confirmed_payload_digest: str,
    activation_authorization_digest: str,
    runtime_identity_digest: str,
    actor_identity: str,
    correlation_id: str,
    max_runs: int,
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    campaign_version = _create_run_adapter_required_string(
        campaign_version,
        "campaign_version",
    )
    _create_run_adapter_sha(workset_sha256, "workset_sha256")
    confirmed_payload_digest = _create_run_adapter_sha(
        confirmed_payload_digest,
        "confirmed_payload_digest",
    )
    activation_authorization_digest = _create_run_adapter_sha(
        activation_authorization_digest,
        "activation_authorization_digest",
    )
    runtime_identity_digest = _create_run_adapter_sha(
        runtime_identity_digest,
        "runtime_identity_digest",
    )
    actor_identity = _create_run_adapter_required_string(
        actor_identity,
        "actor_identity",
    )
    correlation_id = _create_run_adapter_required_string(
        correlation_id,
        "correlation_id",
    )
    if max_runs != 1:
        raise ValueError("create-run adapter requires max_runs=1 downstream contract")
    resolved_repo = repo_root.resolve(strict=True)
    resolved_run_root, resolved_queue_root, resolved_state_root = (
        _create_run_adapter_roots(
            run_root=run_root,
            queue_root=queue_root,
            state_root=state_root,
        )
    )
    _validate_formal_runtime(resolved_queue_root, resolved_repo)
    if (
        not isinstance(workset, Mapping)
        or set(workset)
        != {"schema_version", "campaign_version", "lanes", "items", "summary"}
        or workset.get("schema_version") != 1
        or not isinstance(workset.get("lanes"), list)
        or not isinstance(workset.get("items"), list)
    ):
        raise ValueError("single-source create-only adapter workset is invalid")
    if workset.get("campaign_version") != campaign_version:
        raise ValueError("create-run adapter campaign version drift")
    items = workset["items"]
    if len(items) != 1:
        raise ValueError("single-source create-only adapter requires exactly one item")
    exact = _create_run_adapter_single_exact_tuple(exact_tuples)
    if workset.get("lanes") != [exact["lane"]]:
        raise ValueError("single-source create-only adapter workset lane drift")
    if _create_run_adapter_digest(workset) != workset_sha256:
        raise ValueError("create-run adapter workset SHA drift")
    item = _create_run_adapter_work_item(
        items[0],
        campaign_version=campaign_version,
    )
    if item["lane"] not in APF_CREATE_RUN_ADAPTER_SOURCE_LANES:
        raise ValueError("single-source create-only adapter requires a source lane")
    if any(
        exact[key] != item[key]
        for key in ("lane", "work_id", "article_id", "locale")
    ):
        raise ValueError("create-run adapter exact work identity differs")

    run_id = _create_run_adapter_source_run_id(item)
    mode = "create" if item["lane"] == "new" else "rewrite_existing_body"
    run_record = {
        "lane": item["lane"],
        "run_id": run_id,
        "mode": mode,
        "work_id": item["work_id"],
        "article_id": item["article_id"],
        "locale": item["locale"],
        "run_dir": str((resolved_run_root / run_id).resolve()),
        "stage": "source",
        "depends_on": [],
    }
    plan = {
        "schema_version": 1,
        "entrypoint": "scripts.agy_gemini_coordinator:create_single_source_run_adapter",
        "campaign_version": campaign_version,
        "workset_sha256": workset_sha256,
        "confirmed_payload_digest": confirmed_payload_digest,
        "activation_authorization_digest": activation_authorization_digest,
        "runtime_identity_digest": runtime_identity_digest,
        "actor_identity": actor_identity,
        "correlation_id": correlation_id,
        "downstream_contract": {"max_runs": max_runs},
        "roots": {
            "repo_root": str(resolved_repo),
            "run_root": str(resolved_run_root),
            "queue_root": str(resolved_queue_root),
            "state_root": str(resolved_state_root),
        },
        "runs": [run_record],
    }
    plan["plan_digest"] = _create_run_adapter_digest(plan)
    plan["expected_write_set"] = _create_run_adapter_write_set(plan)
    return plan, {item["lane"]: item}


def _create_run_adapter_new_brief(
    repo_root: Path,
    item: Mapping[str, str],
    run_id: str,
    *, matrix_source: dict[str, Any] | None = None,
    inventory_snapshot: list[dict[str, Any]] | None = None, as_of_date: Any = None,
) -> dict[str, Any]:
    if matrix_source is not None:
        if matrix_source.get("locale") != item.get("locale"):
            raise ValueError("locale matrix adapter locale differs from source")
        rows, targets = pipeline._pinned_matrix_targets(
            repo_root, matrix_source, inventory_snapshot=inventory_snapshot, as_of_date=as_of_date,
        )
        row = next((row for row in rows if row["id"] == item["article_id"]), None)
        if row is None:
            raise ValueError("locale matrix article is absent or already present in fixed inventory")
        target = targets[item["article_id"]]
        source = json.loads(pipeline.compact_json_bytes(matrix_source))
    else:
        authority = {
            str(row.get("id") or ""): row
            for row in [
                *pipeline._matrix_rows((repo_root / pipeline.MATRIX_PLAN).read_text(encoding="utf-8")),
                *pipeline._structured_matrix_rows(repo_root / pipeline.MATRIX_V2_PLAN),
            ]
        }
        row = authority.get(item["article_id"])
        if row is None:
            raise ValueError("create-run adapter new article is not in matrix authority")
        target = pipeline._matrix_targets(repo_root, [row])[item["article_id"]]
        source = {"type": "matrix", "paths": [pipeline.MATRIX_PLAN.as_posix(), pipeline.MATRIX_V2_PLAN.as_posix()]}
    brief = {
        "schema_version": pipeline.SCHEMA_VERSION,
        "run_id": run_id,
        "mode": "create",
        "campaign_version": item["campaign_version"],
        "source": source,
        "articles": [
            {
                "matrix": row,
                "target": target,
                "policy": pipeline.compact_publication_policy() if matrix_source is None or matrix_source["locale"] == "zh-TW" else pipeline.compact_publication_policy(matrix_source["locale"]),
            }
        ],
    }
    pipeline.validate_new_brief(brief)
    return brief


def _create_run_adapter_rewrite_brief(
    repo_root: Path,
    item: Mapping[str, str],
    run_id: str,
) -> dict[str, Any]:
    records = {
        str(record.get("id") or ""): record
        for record in publisher.legacy_article_records(repo_root)
    }
    record = records.get(item["article_id"])
    inventory_item = pipeline._existing_rewrite_inventory(repo_root).get(
        item["article_id"]
    )
    if record is None or inventory_item is None:
        raise ValueError("create-run adapter rewrite article is not in legacy inventory")
    brief = {
        "schema_version": pipeline.SCHEMA_VERSION,
        "run_id": run_id,
        "mode": "rewrite_existing_body",
        "campaign_version": item["campaign_version"],
        "source_commit": _head_sha(repo_root),
        "sort_contract": "apf_004_exact_create_run_adapter",
        "articles": [_legacy_rewrite_article_brief(record, inventory_item)],
    }
    pipeline.validate_rewrite_brief(brief)
    return brief


def _create_run_adapter_source_briefs(
    plan: Mapping[str, Any],
    by_lane: Mapping[str, Mapping[str, str]],
) -> dict[str, dict[str, Any]]:
    repo_root = Path(str(plan["roots"]["repo_root"]))
    run_by_lane = {
        str(record["lane"]): record
        for record in plan["runs"]
        if record["lane"] in APF_CREATE_RUN_ADAPTER_SOURCE_LANES
    }
    return {
        "new": _create_run_adapter_new_brief(
            repo_root,
            by_lane["new"],
            str(run_by_lane["new"]["run_id"]),
        ),
        "rewrite": _create_run_adapter_rewrite_brief(
            repo_root,
            by_lane["rewrite"],
            str(run_by_lane["rewrite"]["run_id"]),
        ),
    }


def _create_run_adapter_single_source_brief(
    plan: Mapping[str, Any],
    by_lane: Mapping[str, Mapping[str, str]],
) -> dict[str, dict[str, Any]]:
    repo_root = Path(str(plan["roots"]["repo_root"]))
    record = plan["runs"][0]
    lane = str(record["lane"])
    if lane == "new":
        return {
            lane: _create_run_adapter_new_brief(
                repo_root,
                by_lane[lane],
                str(record["run_id"]),
            )
        }
    if lane == "rewrite":
        return {
            lane: _create_run_adapter_rewrite_brief(
                repo_root,
                by_lane[lane],
                str(record["run_id"]),
            )
        }
    raise ValueError("single-source create-only adapter requires a source lane")


def _create_run_adapter_write_set(plan: Mapping[str, Any]) -> list[str]:
    queue_root = Path(str(plan["roots"]["queue_root"]))
    paths: list[Path] = []
    for record in plan["runs"]:
        run_id = str(record["run_id"])
        if record["lane"] in APF_CREATE_RUN_ADAPTER_SOURCE_LANES:
            paths.append(Path(str(record["run_dir"])) / "brief.json")
            paths.append(_state_path(run_id, queue_root))
        else:
            paths.append(_create_run_adapter_pending_path(queue_root, run_id))
    paths.append(_create_run_adapter_transaction_path(queue_root, str(plan["plan_digest"])))
    return [str(path.resolve(strict=False)) for path in paths]


def _create_run_adapter_pending_path(queue_root: Path, run_id: str) -> Path:
    opaque_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    return queue_root / "translation-pending-dependencies" / f"{opaque_id}.json"


def _create_run_adapter_transaction_path(queue_root: Path, plan_digest: str) -> Path:
    return queue_root / "apf-create-run-transactions" / f"{plan_digest}.json"


def _create_run_adapter_existing_json(path: Path, label: str) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} receipt is damaged") from error
    if not isinstance(value, dict):
        raise ValueError(f"{label} receipt is damaged")
    return value


def _create_run_adapter_preflight_apply(
    plan: Mapping[str, Any],
    source_briefs: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    queue_root = Path(str(plan["roots"]["queue_root"]))
    source_records = {
        str(record["lane"]): record
        for record in plan["runs"]
        if record["lane"] in APF_CREATE_RUN_ADAPTER_SOURCE_LANES
    }
    pending_payloads = _create_run_adapter_pending_payloads(plan)
    for lane, record in source_records.items():
        run_dir = Path(str(record["run_dir"]))
        brief_path = run_dir / "brief.json"
        existing_brief = _create_run_adapter_existing_json(brief_path, "run")
        if existing_brief is not None and existing_brief != source_briefs[lane]:
            raise ValueError("create-run adapter run identity collision")
        state_path = _state_path(str(record["run_id"]), queue_root)
        existing_state = _create_run_adapter_existing_json(state_path, "run state")
        if existing_state is not None and (
            existing_state.get("run_id") != record["run_id"]
            or existing_state.get("run_dir") != str(run_dir.resolve())
            or existing_state.get("status") not in {"active", "complete"}
        ):
            raise ValueError("create-run adapter run identity collision")
    for run_id, pending in pending_payloads.items():
        existing_pending = _create_run_adapter_existing_json(
            _create_run_adapter_pending_path(queue_root, run_id),
            "pending dependency",
        )
        if existing_pending is not None and existing_pending != pending:
            raise ValueError("create-run adapter pending dependency collision")
    transaction_path = _create_run_adapter_transaction_path(
        queue_root,
        str(plan["plan_digest"]),
    )
    existing_transaction = _create_run_adapter_existing_json(
        transaction_path,
        "transaction",
    )
    if existing_transaction is not None and (
        existing_transaction.get("schema_version") != 1
        or existing_transaction.get("plan_digest") != plan["plan_digest"]
        or existing_transaction.get("exact_run_ids") != [record["run_id"] for record in plan["runs"]]
    ):
        raise ValueError("create-run adapter transaction receipt is damaged")
    return pending_payloads


def _create_run_adapter_pending_payloads(
    plan: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    payloads: dict[str, dict[str, Any]] = {}
    for record in plan["runs"]:
        if record["lane"] not in APF_CREATE_RUN_ADAPTER_TRANSLATION_LANES:
            continue
        payload = {
            "schema_version": 1,
            "status": "pending_source_completion",
            "owner": "scripts.agy_gemini_coordinator:create_campaign_run_adapter",
            "plan_digest": plan["plan_digest"],
            "campaign_version": plan["campaign_version"],
            "lane": record["lane"],
            "run_id": record["run_id"],
            "work_id": record["work_id"],
            "source_article_id": record["article_id"],
            "locale": record["locale"],
            "depends_on": record["depends_on"],
            "source_completion_required": True,
        }
        payload["payload_digest"] = _create_run_adapter_digest(payload)
        payloads[str(record["run_id"])] = payload
    return payloads


def create_campaign_run_adapter(
    *,
    repo_root: Path,
    workset: Mapping[str, Any],
    exact_tuples: Iterable[Mapping[str, str]],
    run_root: Path,
    queue_root: Path,
    state_root: Path,
    campaign_version: str,
    workset_sha256: str,
    confirmed_payload_digest: str,
    activation_authorization_digest: str,
    runtime_identity_digest: str,
    actor_identity: str,
    correlation_id: str,
    plan_only: bool,
    max_runs: int = 1,
) -> dict[str, Any]:
    """將已確認四 lane APF tuple 轉為可重算且可 resume 的 create-run identity。"""
    plan = _create_run_adapter_plan(
        repo_root=repo_root,
        workset=workset,
        exact_tuples=exact_tuples,
        run_root=run_root,
        queue_root=queue_root,
        state_root=state_root,
        campaign_version=campaign_version,
        workset_sha256=workset_sha256,
        confirmed_payload_digest=confirmed_payload_digest,
        activation_authorization_digest=activation_authorization_digest,
        runtime_identity_digest=runtime_identity_digest,
        actor_identity=actor_identity,
        correlation_id=correlation_id,
        max_runs=max_runs,
    )
    by_lane = {
        str(item["lane"]): item
        for item in workset["items"]
        if isinstance(item, Mapping)
    }
    source_briefs = _create_run_adapter_source_briefs(plan, by_lane)
    result = {
        "schema_version": 1,
        "status": "planned" if plan_only else "applied",
        "entrypoint": plan["entrypoint"],
        "campaign_version": plan["campaign_version"],
        "plan_digest": plan["plan_digest"],
        "exact_run_ids": [record["run_id"] for record in plan["runs"]],
        "runs": plan["runs"],
        "dependency_graph": {
            record["run_id"]: record["depends_on"]
            for record in plan["runs"]
        },
        "expected_write_set": plan["expected_write_set"],
        "production_mutation": False,
    }
    if plan_only:
        return result
    queue_root_resolved = Path(str(plan["roots"]["queue_root"]))
    pending_payloads = _create_run_adapter_preflight_apply(plan, source_briefs)
    created_registered = 0
    created_pending = 0
    for record in plan["runs"]:
        if record["lane"] not in APF_CREATE_RUN_ADAPTER_SOURCE_LANES:
            continue
        lane = str(record["lane"])
        run_dir = Path(str(record["run_dir"]))
        state_path = _state_path(str(record["run_id"]), queue_root_resolved)
        state_existed = state_path.exists()
        brief_path = run_dir / "brief.json"
        if not brief_path.exists():
            atomic_write_json(brief_path, source_briefs[lane])
        register_run(
            run_dir,
            queue_root_resolved,
            correlation_id=str(plan["correlation_id"]),
        )
        if not state_existed:
            created_registered += 1
    for run_id, pending in pending_payloads.items():
        path = _create_run_adapter_pending_path(queue_root_resolved, run_id)
        if path.exists():
            continue
        atomic_write_json(path, pending)
        created_pending += 1
    transaction = {
        "schema_version": 1,
        "status": "applied",
        "plan_digest": plan["plan_digest"],
        "exact_run_ids": [record["run_id"] for record in plan["runs"]],
        "created": {
            "registered": created_registered,
            "pending_dependencies": created_pending,
        },
        "updated_at": _now(),
    }
    transaction_path = _create_run_adapter_transaction_path(
        queue_root_resolved,
        str(plan["plan_digest"]),
    )
    if not transaction_path.exists():
        atomic_write_json(transaction_path, transaction)
    return {
        **result,
        "created": {
            "registered": created_registered,
            "pending_dependencies": created_pending,
        },
        "transaction_receipt": str(transaction_path.resolve()),
    }


def create_single_source_run_adapter(
    *,
    repo_root: Path,
    workset: Mapping[str, Any],
    exact_tuples: Iterable[Mapping[str, str]],
    run_root: Path,
    queue_root: Path,
    state_root: Path,
    campaign_version: str,
    workset_sha256: str,
    confirmed_payload_digest: str,
    activation_authorization_digest: str,
    runtime_identity_digest: str,
    actor_identity: str,
    correlation_id: str,
    plan_only: bool,
    max_runs: int = 1,
) -> dict[str, Any]:
    """將一筆已授權 source APF tuple 轉為 create-only run identity。"""
    plan, by_lane = _create_single_source_run_adapter_plan(
        repo_root=repo_root,
        workset=workset,
        exact_tuples=exact_tuples,
        run_root=run_root,
        queue_root=queue_root,
        state_root=state_root,
        campaign_version=campaign_version,
        workset_sha256=workset_sha256,
        confirmed_payload_digest=confirmed_payload_digest,
        activation_authorization_digest=activation_authorization_digest,
        runtime_identity_digest=runtime_identity_digest,
        actor_identity=actor_identity,
        correlation_id=correlation_id,
        max_runs=max_runs,
    )
    result = {
        "schema_version": 1,
        "status": "planned" if plan_only else "applied",
        "entrypoint": plan["entrypoint"],
        "campaign_version": plan["campaign_version"],
        "plan_digest": plan["plan_digest"],
        "exact_run_ids": [record["run_id"] for record in plan["runs"]],
        "runs": plan["runs"],
        "dependency_graph": {
            record["run_id"]: record["depends_on"]
            for record in plan["runs"]
        },
        "expected_write_set": plan["expected_write_set"],
        "production_mutation": False,
    }
    if plan_only:
        return result
    source_briefs = _create_run_adapter_single_source_brief(plan, by_lane)
    queue_root_resolved = Path(str(plan["roots"]["queue_root"]))
    _create_run_adapter_preflight_apply(plan, source_briefs)
    created_registered = 0
    for record in plan["runs"]:
        lane = str(record["lane"])
        run_dir = Path(str(record["run_dir"]))
        state_path = _state_path(str(record["run_id"]), queue_root_resolved)
        state_existed = state_path.exists()
        brief_path = run_dir / "brief.json"
        if not brief_path.exists():
            atomic_write_json(brief_path, source_briefs[lane])
        register_run(
            run_dir,
            queue_root_resolved,
            correlation_id=str(plan["correlation_id"]),
        )
        if not state_existed:
            created_registered += 1
    transaction = {
        "schema_version": 1,
        "status": "applied",
        "plan_digest": plan["plan_digest"],
        "exact_run_ids": [record["run_id"] for record in plan["runs"]],
        "created": {
            "registered": created_registered,
            "pending_dependencies": 0,
        },
        "updated_at": _now(),
    }
    transaction_path = _create_run_adapter_transaction_path(
        queue_root_resolved,
        str(plan["plan_digest"]),
    )
    if not transaction_path.exists():
        atomic_write_json(transaction_path, transaction)
    return {
        **result,
        "created": {
            "registered": created_registered,
            "pending_dependencies": 0,
        },
        "transaction_receipt": str(transaction_path.resolve()),
    }


def _slug_part(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip()).strip("-").lower()
    return slug[:80] or "article"


def _next_legacy_rewrite_run_id(run_root: Path, queue_root: Path, base_run_id: str) -> str:
    """保留歷史 run/state，為重新排程挑選第一個未使用的 lineage ID。"""
    retries = (
        f"{base_run_id}-retry-{index:02d}"
        for index in range(1, MAX_LEGACY_REWRITE_LINEAGE_RETRIES + 1)
    )
    candidates = [base_run_id, *retries]
    for candidate in candidates:
        if not (run_root / candidate).exists() and not _state_path(candidate, queue_root).exists():
            return candidate
    raise ValueError("legacy rewrite run lineage exhausted")


def _head_sha(repo_root: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        **formal_runtime.runtime_work_child_transport(),
    ).stdout.strip()


def _next_new_matrix_run_prefix(run_root: Path, queue_root: Path) -> str:
    today = datetime.now().astimezone().strftime("%Y%m%d")
    stem = f"auto-new-v1-{today}"
    used: set[str] = set()
    if run_root.exists():
        used.update(path.name for path in run_root.iterdir() if path.is_dir())
    for path in sorted((queue_root / "runs").glob("*.json")) if (queue_root / "runs").exists() else []:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        run_id = str(state.get("run_id") or "")
        if run_id:
            used.add(run_id)
    index = 1
    while True:
        prefix = f"{stem}-{index:03d}"
        if not any(item == prefix or item.startswith(f"{prefix}-") for item in used):
            return prefix
        index += 1


def _seed_exact_new_matrix_run(
    repo_root: Path,
    queue_root: Path,
    run_root: Path,
    exact_run_id: str,
    max_articles_per_run: int,
    *, matrix_source: dict[str, Any] | None = None, inventory_snapshot: list[dict[str, Any]] | None = None,
    publisher_state_root: Path | None = None, publisher_journal: publisher.MutationJournal | None = None,
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> dict[str, Any]:
    if EXACT_RUN_ID_PATTERN.fullmatch(exact_run_id) is None:
        raise ValueError("exact run id format is invalid")
    locale = matrix_source["locale"] if matrix_source is not None else None
    campaign = create_redraft.load_campaign(repo_root) if locale in (None, "zh-TW") else None
    if campaign is not None:
        create_redraft._registry(queue_root)
    policy = publisher.resolve_locale_policy(repo_root, daily_total=daily_total, enabled_locales=enabled_locales)
    if policy is not None:
        journal = publisher_journal or publisher.MutationJournal(repo_root, publisher.run_git)
        with journal.state_scope(publisher_state_root, blocking=True):
            journal._acquire_state(blocking=True)
            current = publisher.locale_daily_quota_usage(repo_root, queue_root, publisher_state_root,
                datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat(), **policy)
            if (locale not in policy["enabled_locales"] or current["per_locale_limit"] <= current["published"][locale] + len(current["in_flight"][locale])
                    or current["legacy_in_flight"][locale]):
                raise publisher.LocaleQuotaFull("daily_limit or legacy_drain")
    run_dir = run_root / exact_run_id
    correlation_id = secrets.token_hex(16)
    reservation_token = secrets.token_hex(16)
    staging_token_root = run_root / ".exact-run-staging" / reservation_token
    staging_run_dir = staging_token_root / exact_run_id
    _reserve_run_identity(
        exact_run_id,
        run_dir,
        queue_root,
        correlation_id,
        reservation_token,
    )
    try:
        active_create_before = _active_count_by_mode(queue_root, "create", locale=locale or "zh-TW",
            **({"eligible_run_ids": set(current["eligible_run_ids"])} if policy is not None else {}))
        excluded_ids = _registered_article_ids_by_mode(queue_root, "create", locale=locale or "zh-TW",
            publisher_state_root=publisher_state_root)
        if campaign is not None:
            excluded_ids.update(item["article_id"] for key in ("ready", "held") for item in campaign[key])
        if matrix_source is not None and inventory_snapshot is not None:
            excluded_ids.update(pipeline.locale_topic_exclusions(locale, inventory_snapshot, rows=pipeline.load_pinned_locale_matrix_rows(repo_root, matrix_source)))
        paths = pipeline.prepare_matrix_runs(
            repo_root,
            exact_run_id,
            output_root=staging_token_root,
            limit=min(1, max_articles_per_run),
            exclude_ids=excluded_ids,
            max_articles_per_run=min(1, max_articles_per_run),
            exact_run_id=exact_run_id,
            **({"matrix_source": matrix_source, "inventory_snapshot": inventory_snapshot,
                "as_of_date": datetime.now(publisher.CONTINUOUS_TIMEZONE).date()} if matrix_source is not None else {}),
        )
        if paths != [staging_run_dir / "brief.json"]:
            raise ValueError("exact run identity could not be allocated")
        state = _activate_run_reservation(
            exact_run_id,
            staging_run_dir,
            run_dir,
            queue_root,
            correlation_id,
            reservation_token,
            **({"publisher_state_root": publisher_state_root, "publisher_journal": publisher_journal} if matrix_source is not None else {}),
            **(policy or {}),
        )
        return {
            "status": "seeded",
            "created": 1,
            "created_run_ids": [str(state["run_id"])],
            "active_create_before": active_create_before,
        }
    except BaseException:
        try:
            _cleanup_staging(staging_token_root)
        finally:
            _release_run_reservation(
                exact_run_id,
                run_dir,
                queue_root,
                correlation_id,
                reservation_token,
            )
        raise


def _seed_create_redraft(
    repo_root: Path, queue_root: Path, run_root: Path, campaign: dict[str, Any],
    *, matrix_source: dict[str, Any] | None = None, publisher_state_root: Path | None = None,
    publisher_journal: publisher.MutationJournal | None = None,
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    brief = create_redraft._next_brief(repo_root, queue_root, run_root, campaign)
    if brief is None:
        return None
    if matrix_source is not None:
        brief = {**brief, "source": matrix_source}
        pipeline.validate_locale_matrix_brief(repo_root, brief)
    run_id = brief["run_id"]
    run_dir = run_root / run_id
    correlation_id, token = secrets.token_hex(16), secrets.token_hex(16)
    staging_root = run_root / ".exact-run-staging" / token
    staging_dir = staging_root / run_id
    _reserve_run_identity(run_id, run_dir, queue_root, correlation_id, token)
    try:
        staging_dir.mkdir(parents=True, exist_ok=False)
        pipeline.write_json(staging_dir / "brief.json", brief)
        prepared = _brief(staging_dir)
        state = {
            "run_id": run_id, "identity_envelope": _identity_envelope_from_brief(prepared),
            "create_redraft": prepared["create_redraft"],
        }
        create_redraft.validate_lineage(repo_root, queue_root, state, prepared)
        create_redraft._admission(repo_root, queue_root, prepared)
        return _activate_run_reservation(run_id, staging_dir, run_dir, queue_root, correlation_id, token,
            publisher_state_root=publisher_state_root, publisher_journal=publisher_journal,
            daily_total=daily_total, enabled_locales=enabled_locales)
    except BaseException:
        try:
            _cleanup_staging(staging_root)
        finally:
            _release_run_reservation(run_id, run_dir, queue_root, correlation_id, token)
        raise


def seed_new_matrix_runs(
    repo_root: Path,
    queue_root: Path,
    run_root: Path,
    *,
    min_active_runs: int = DEFAULT_NEW_MATRIX_MIN_ACTIVE_RUNS,
    max_new_runs: int = DEFAULT_NEW_MATRIX_MAX_NEW_RUNS_PER_CYCLE,
    max_articles_per_run: int = DEFAULT_NEW_MATRIX_MAX_ARTICLES_PER_RUN,
    exact_run_id: str | None = None,
    locales: Iterable[str] | None = None, publisher_state_root: Path | None = None,
    publisher_journal: publisher.MutationJournal | None = None,
    daily_total: int | None = None,
) -> dict[str, Any]:
    """自動從內容矩陣挑未登記的新文，建立 create run 並交給 coordinator。"""
    policy = publisher.resolve_locale_policy(repo_root, **({"daily_total": daily_total, "enabled_locales": locales} if daily_total is not None else {}))
    if policy is not None:
        if locales is not None and tuple(locales) != policy["enabled_locales"]:
            raise ValueError("matrix locales differ from shared locale policy")
        locales = policy["enabled_locales"]
        if not locales or policy["daily_total"] // len(locales) == 0:
            return {"status": "daily_limit", "created": 0, "created_run_ids": [], "locales": []}
    if locales is not None:
        selected_locales = list(locales)
        if not selected_locales or len(set(selected_locales)) != len(selected_locales):
            raise ValueError("matrix locales must be non-empty and unique")
        for locale in selected_locales:
            pipeline._locale_matrix_paths(locale)
        if exact_run_id is not None and len(selected_locales) != 1:
            raise ValueError("exact matrix entry requires one locale")
        _validate_formal_runtime(queue_root, repo_root)
        state_root = publisher_state_root or (publisher_journal._state_root if publisher_journal else None)
        if state_root is None and os.environ.get("PANTHEON_FORMAL_RUNTIME") == "1":
            state_root = Path(os.environ["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"])
        if state_root is None or not state_root.is_absolute():
            raise ValueError("locale matrix entry requires explicit publisher_state_root")
        state_root = state_root.resolve()
        if min_active_runs <= 0 or max_new_runs <= 0 or max_articles_per_run <= 0:
            return {"status": "disabled", "created": 0, "created_run_ids": []}
        created, items = [], []
        # 原view建立在common journal之前；已有view/journal的caller借同物件。
        view_scope = nullcontext(publisher_journal.repo_root) if publisher_journal else publisher._transaction_worktree_or_busy(repo_root, state_root)
        with view_scope as view:
            if view is None:
                return {"status": "busy", "created": 0, "created_run_ids": []}
            # 只有自有隔離 view 可鎖外準備；借來的 journal 保持原鎖與生命週期。
            prepare_commit = None
            prepared_sources: dict[str, Any] = {}
            prepared_inventory: dict[str, Any] = {}
            if publisher_journal is None:
                prepare_commit = pipeline._locale_matrix_git(view, "rev-parse", "refs/remotes/origin/main^{commit}").strip()
                for locale in selected_locales:
                    # 各語系的原例外延至實際使用處，未消費的盤點不影響其他語系。
                    try:
                        prepared_sources[locale] = pipeline.build_locale_matrix_source(view, locale, prepare_commit)
                    except Exception as error:
                        prepared_sources[locale] = error
                    try:
                        prepared_inventory[locale] = pipeline._registry_inventory(view, locale=locale)
                    except Exception as error:
                        prepared_inventory[locale] = error
            journal = publisher_journal or publisher.MutationJournal(view, publisher.run_git)
            with publisher.prepared_state_scope(journal, queue_root, state_root, blocking=False) as admitted:
                if not admitted:
                    return {"status": "busy", "created": 0, "created_run_ids": []}
                journal._acquire_state(blocking=True)
                commit = pipeline._locale_matrix_git(view, "rev-parse", "refs/remotes/origin/main^{commit}").strip()
                if prepare_commit is not None and commit != prepare_commit:
                    return {"status": "busy", "created": 0, "created_run_ids": []}
                usage: dict[str, Any] | None = None
                registered_by_locale: dict[str, set[str]] | None = None
                for locale in _new_matrix_locale_order(queue_root, selected_locales):
                    if len(created) >= max_new_runs:
                        items.append({"locale": locale, "status": "cycle_limit", "created": 0})
                        continue
                    try:
                        if policy is not None:
                            day = datetime.now(publisher.CONTINUOUS_TIMEZONE).date().isoformat()
                            if usage is None or usage["day"] != day:
                                usage = publisher.locale_daily_quota_usage(view, queue_root, state_root, day, **policy,
                                    **({"publisher_journal": journal, "_inventory_by_locale": prepared_inventory,
                                        "_inventory_commit": prepare_commit} if prepare_commit is not None else {}))
                            if usage["legacy_in_flight"][locale]:
                                items.append({"locale": locale, "status": "legacy_drain", "created": 0, "run_ids": usage["legacy_in_flight"][locale]})
                                continue
                            if usage["published"][locale] + len(usage["in_flight"][locale]) >= usage["per_locale_limit"]:
                                items.append({"locale": locale, "status": "daily_limit", "created": 0})
                                continue
                        # 滿佇列先讓位，避免持 publisher 鎖重掃未使用的題庫與 registry。
                        active = _active_count_by_mode(queue_root, "create", locale=locale,
                            **({"eligible_run_ids": set(usage["eligible_run_ids"])} if policy is not None else {}))
                        if exact_run_id is None and active >= min_active_runs:
                            items.append({"locale": locale, "status": "active_floor_met", "created": 0})
                            continue
                        # 以下可能登記／修復 run；只有證實未改配額的空 backlog 可沿用。
                        before_prepare_usage = usage
                        usage = None
                        if prepare_commit is None:
                            source = pipeline.build_locale_matrix_source(view, locale, commit)
                            inventory = pipeline._registry_inventory(view, locale=locale)
                        else:
                            source = prepared_sources[locale]
                            if isinstance(source, Exception):
                                raise source
                            inventory = prepared_inventory[locale]
                            if isinstance(inventory, Exception):
                                raise inventory
                        campaign = create_redraft.load_campaign(view) if locale == "zh-TW" and exact_run_id is None else None
                        if policy is not None:
                            pipeline.locale_topic_exclusions(locale, inventory, rows=pipeline.load_pinned_locale_matrix_rows(view, source))
                        if campaign is not None:
                            create_redraft._registry(queue_root)
                        if exact_run_id is None:
                            if policy is None:
                                excluded = _registered_article_ids_by_mode(queue_root, "create", locale=locale,
                                    publisher_state_root=state_root)
                            else:
                                if registered_by_locale is None:
                                    registered_by_locale = _registered_article_ids_by_locale(queue_root, "create",
                                        publisher_state_root=state_root)
                                excluded = set(registered_by_locale.get(locale, ()))
                            if campaign is not None:
                                excluded.update(item["article_id"] for key in ("ready", "held") for item in campaign[key])
                            excluded.update(pipeline.locale_topic_exclusions(locale, inventory, rows=pipeline.load_pinned_locale_matrix_rows(view, source)))
                            if not any(row["id"] not in excluded and not pipeline._row_is_present(row, inventory)
                                       for row in pipeline.load_pinned_locale_matrix_rows(view, source)):
                                redraft_args = {"matrix_source": source, "publisher_state_root": state_root,
                                    "publisher_journal": journal, **policy} if policy is not None else {}
                                state = _seed_create_redraft(view, queue_root, run_root, campaign,
                                    **redraft_args) if campaign is not None else None
                                if state is not None:
                                    registered_by_locale = None
                                    created.append(str(state["run_id"]))
                                    items.append({"locale": locale, "status": "seeded", "created": 1,
                                                  "created_run_ids": [str(state["run_id"])]})
                                    continue
                                usage = before_prepare_usage
                                items.append({"locale": locale, "status": "backlog_empty", "created": 0})
                                continue
                        run_id = exact_run_id or (_next_new_matrix_run_prefix(run_root, queue_root) + "-01")
                        registered_by_locale = None  # 登記／修復前失效，下一語系重驗。
                        result = _seed_exact_new_matrix_run(view, queue_root, run_root, run_id, max_articles_per_run,
                            matrix_source=source, inventory_snapshot=inventory,
                            publisher_state_root=state_root, publisher_journal=journal, **(policy or {}))
                        created.extend(result["created_run_ids"])
                        items.append({"locale": locale, **result})
                    except publisher.LocaleQuotaFull as error:
                        registered_by_locale = None
                        items.append({"locale": locale, "status": "daily_limit", "created": 0, "reason": str(error)})
                    except ValueError as error:
                        registered_by_locale = None
                        if exact_run_id is not None:
                            raise
                        items.append({"locale": locale, "status": "unavailable", "created": 0, "error": str(error)})
        return {"status": "seeded" if created else "daily_limit" if items and all(i["status"] in {"daily_limit", "legacy_drain"} for i in items) else "idle", "created": len(created),
                "created_run_ids": created, "locales": items}
    if exact_run_id is not None:
        return _seed_exact_new_matrix_run(
            repo_root,
            queue_root,
            run_root,
            exact_run_id,
            max_articles_per_run,
        )
    if min_active_runs <= 0 or max_new_runs <= 0 or max_articles_per_run <= 0:
        return {"status": "disabled", "created": 0, "created_run_ids": []}
    campaign = create_redraft.load_campaign(repo_root)
    if campaign is not None:
        # 先只讀驗明，避免既有相容性掃描回填本輪須保留的歷史原件。
        create_redraft._registry(queue_root)
    active_create = _active_count_by_mode(queue_root, "create", locale="zh-TW")
    if active_create >= min_active_runs:
        return {"status": "active_floor_met", "created": 0, "created_run_ids": [], "active_create": active_create}

    created: list[str] = []
    excluded_ids = _registered_article_ids_by_mode(queue_root, "create", locale="zh-TW",
        publisher_state_root=publisher_state_root)
    if campaign is not None:
        excluded_ids.update(item["article_id"] for key in ("ready", "held") for item in campaign[key])
    for _ in range(min(1, max_new_runs, min_active_runs - active_create)):
        run_prefix = _next_new_matrix_run_prefix(run_root, queue_root)
        paths = pipeline.prepare_matrix_runs(
            repo_root,
            run_prefix,
            output_root=run_root,
            limit=min(1, max_articles_per_run),
            exclude_ids=excluded_ids,
            max_articles_per_run=min(1, max_articles_per_run),
        )
        if not paths:
            if campaign is not None:
                state = _seed_create_redraft(repo_root, queue_root, run_root, campaign)
                if state is not None:
                    created.append(str(state["run_id"]))
            break
        for brief_path in paths[:1]:
            state = register_run(brief_path.parent, queue_root)
            created.append(str(state["run_id"]))
            brief = _brief(brief_path.parent)
            excluded_ids.update(_create_article_ids_from_brief(brief))
        if len(created) >= max_new_runs:
            break

    return {
        "status": "seeded" if created else "idle",
        "created": len(created),
        "created_run_ids": created,
        "active_create_before": active_create,
    }


def _legacy_rewrite_article_brief(
    record: dict[str, Any],
    inventory_item: dict[str, Any],
) -> dict[str, Any]:
    article_id = str(record["id"])
    source_record = inventory_item.get("record") if isinstance(inventory_item.get("record"), dict) else record
    current_body = inventory_item.get("currentBody")
    immutable_fields = {
        "id": article_id,
        "product": str(source_record.get("product") or source_record.get("articleCategory") or publisher._record_category(record)),
        "slug": str(source_record.get("slug") or ""),
        "serial": publisher._record_serial(record),
        "title": str(source_record.get("title") or record.get("title") or ""),
        "description": str(source_record.get("description") or record.get("description") or ""),
        "answer": str(source_record.get("answer") or record.get("answer") or ""),
        "faq": source_record.get("faq") if isinstance(source_record.get("faq"), list) else [],
        "tags": source_record.get("tags") if isinstance(source_record.get("tags"), list) else [],
        "published": str(inventory_item.get("published") or source_record.get("published") or ""),
        "updated": str(inventory_item.get("updated") or source_record.get("updated") or ""),
        "urlSlug": str(source_record.get("urlSlug") or source_record.get("slug") or record.get("slug") or ""),
        "primaryKeyword": str(source_record.get("primaryKeyword") or record.get("primaryKeyword") or ""),
    }
    return {
        "slot": "article-01",
        "article_id": article_id,
        "identity": {
            "id": article_id,
            "product": immutable_fields["product"],
            "category": publisher._record_category(record),
            "serial": immutable_fields["serial"],
            "slug": immutable_fields["urlSlug"],
            "primaryKeyword": immutable_fields["primaryKeyword"],
            "title": immutable_fields["title"],
        },
        "immutable_fields": immutable_fields,
        "current_body": current_body,
        "current_body_sha256": pipeline.body_sha256(current_body),
        "rewrite_brief": [
            "把正文改得更口語、貼近使用者情境；不要改標題、URL、FAQ、metadata 或文章定位。",
            "每節至少放入一個具體生活場景、可觀察動作或可直接套用的判斷句，避免模板句與空泛雞湯。",
            "保留原本搜尋意圖與主題邊界；不要承諾感情、工作、財富、健康或人生結果。",
        ],
        "source_file": "app/web/static/article-meta.js",
        "body_source": "buildArticleContent",
    }


def _compact_legacy_backlog(backlog: dict[str, Any]) -> dict[str, Any]:
    preview = backlog.get("unattempted_articles")
    return {
        "released": backlog.get("released", 0),
        "clean_approve": backlog.get("clean_approve", 0),
        "publish_ready": backlog.get("publish_ready", 0),
        "retry_deferred": backlog.get("retry_deferred", 0),
        "retry_exhausted": backlog.get("retry_exhausted", 0),
        "retry_invalid": backlog.get("retry_invalid", 0),
        "reject": backlog.get("reject", 0),
        "active_or_incomplete": backlog.get("active_or_incomplete", 0),
        "non_legacy": backlog.get("non_legacy", 0),
        "legacy_total": backlog.get("legacy_total", 0),
        "attempted": backlog.get("attempted", 0),
        "unattempted": backlog.get("unattempted", 0),
        "clean_approve_run_ids": backlog.get("clean_approve_run_ids", []),
        "publish_ready_run_ids": backlog.get("publish_ready_run_ids", []),
        "retry_deferred_run_ids": backlog.get("retry_deferred_run_ids", []),
        "retry_exhausted_run_ids": backlog.get("retry_exhausted_run_ids", []),
        "retry_invalid_run_ids": backlog.get("retry_invalid_run_ids", []),
        "reject_run_ids": backlog.get("reject_run_ids", []),
        "unattempted_preview": preview[:5] if isinstance(preview, list) else [],
        "repair_rejects_allowed": backlog.get("repair_rejects_allowed", False),
    }


def seed_legacy_rewrite_runs(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    run_root: Path,
    *,
    max_new_runs: int = DEFAULT_LEGACY_MAX_NEW_RUNS_PER_CYCLE,
    max_active_runs: int = MAX_ACTIVE_RUNS_PER_CYCLE,
    source_commit: str | None = None,
) -> dict[str, Any]:
    """自動挑最前面的未掃舊文，建立私密 rewrite run 並登記到 coordinator。"""
    if max_new_runs <= 0:
        return {"status": "disabled", "created": 0, "created_run_ids": []}

    active_count = _active_count_by_mode(queue_root, "rewrite_existing_body")
    if active_count >= max_active_runs:
        return {"status": "active_limit", "created": 0, "created_run_ids": [], "active": active_count}

    legacy_records = publisher.legacy_article_records(repo_root)
    allowed_article_ids = {str(record["id"]) for record in legacy_records}
    backlog = publisher.summarize_legacy_rewrite_backlog(
        queue_root,
        state_root,
        allowed_article_ids=allowed_article_ids,
        legacy_records=legacy_records,
    )
    publish_ready = backlog.get("publish_ready", backlog["clean_approve"])
    buffered_rewrite_work = active_count + publish_ready
    if publish_ready > 0 and buffered_rewrite_work >= max_active_runs:
        return {"status": "publish_ready_first", "created": 0, "created_run_ids": [], "backlog": _compact_legacy_backlog(backlog)}
    if backlog.get("retry_deferred", 0) > 0 or backlog.get("retry_invalid", 0) > 0:
        return {"status": "rewrite_retry_blocked", "created": 0, "created_run_ids": [], "backlog": _compact_legacy_backlog(backlog)}
    if backlog["unattempted"] <= 0:
        status = "rewrite_retry_exhausted" if backlog.get("retry_exhausted", 0) > 0 else "idle"
        return {"status": status, "created": 0, "created_run_ids": [], "backlog": _compact_legacy_backlog(backlog)}

    registered_article_ids = _registered_rewrite_article_ids(queue_root)
    head = source_commit or _head_sha(repo_root)
    capacity = max(0, min(max_new_runs, max_active_runs - buffered_rewrite_work))
    created: list[str] = []
    for record in legacy_records:
        if len(created) >= capacity:
            break
        article_id = str(record.get("id") or "")
        if not article_id or article_id in registered_article_ids:
            continue
        # 沿原排序逐篇讀取將嘗試的正文；缺來源時照原規則往下找。
        inventory_item = pipeline._existing_rewrite_inventory(
            repo_root, article_ids=[article_id],
        ).get(article_id)
        if not inventory_item:
            continue
        base_run_id = f"legacy-auto-sweep-v1-{publisher._record_serial(record)}-{_slug_part(article_id)}"
        run_id = _next_legacy_rewrite_run_id(run_root, queue_root, base_run_id)
        run_dir = run_root / run_id
        article_brief = _legacy_rewrite_article_brief(record, inventory_item)
        brief = {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "rewrite_existing_body",
            "source_commit": head,
            "sort_contract": "legacy_auto_sweep_v1_oldest_unattempted_first",
            "articles": [article_brief],
        }
        pipeline.validate_rewrite_brief(brief)
        pipeline.write_json(run_dir / "brief.json", brief)
        pipeline.write_json(run_dir / "public-brief.json", pipeline.public_model_brief(brief))
        register_run(run_dir, queue_root)
        registered_article_ids.add(article_id)
        created.append(run_id)

    return {
        "status": "seeded" if created else "idle",
        "created": len(created),
        "created_run_ids": created,
        "backlog": _compact_legacy_backlog(backlog),
    }


def _capacity_stop_yield(active_states: list[dict[str, Any]]) -> dict[str, Any]:
    """守門員要停線：立刻結束本輪並釋放工作租約，不推進任何 lane。"""
    return {"status": "busy", "reason": "capacity stop pending", "active": len(active_states),
            "complete": 0, "failed": 0, "runner": {"status": "idle"}}


@formal_runtime.with_runtime_work_lease
def cycle_once(
    queue_root: Path,
    *,
    tick: Tick = run_pipeline_tick,
    process: Process = process_once,
    repo_root: Path | None = None,
    new_matrix_sweep: bool = False,
    new_matrix_locales: Iterable[str] | None = None, publisher_state_root: Path | None = None,
    new_matrix_run_root: Path | None = None,
    new_matrix_min_active_runs: int = DEFAULT_NEW_MATRIX_MIN_ACTIVE_RUNS,
    new_matrix_max_new_runs_per_cycle: int = DEFAULT_NEW_MATRIX_MAX_NEW_RUNS_PER_CYCLE,
    new_matrix_max_articles_per_run: int = DEFAULT_NEW_MATRIX_MAX_ARTICLES_PER_RUN,
    legacy_sweep: bool = False,
    legacy_state_root: Path | None = None,
    legacy_run_root: Path | None = None,
    legacy_max_new_runs_per_cycle: int = DEFAULT_LEGACY_MAX_NEW_RUNS_PER_CYCLE,
    lane_mode: bool = False,
    new_only: bool = False,
    exact_run_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """推進 run 狀態；lane mode 每輪讓四類內容各推進一個 run。"""
    policy = publisher.resolve_locale_policy(repo_root or Path.cwd())
    if policy is not None:
        if publisher_state_root is None and os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"):
            publisher_state_root = Path(os.environ["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"])
        if publisher_state_root is None:
            raise ValueError("independent cycle requires explicit publisher state root")
        if new_matrix_locales is not None and tuple(new_matrix_locales) != policy["enabled_locales"]:
            raise ValueError("matrix locales differ from shared locale policy")
        new_matrix_locales = policy["enabled_locales"]
        new_matrix_sweep, lane_mode, legacy_sweep = exact_run_ids is None, True, False
        new_only = False
    _validate_formal_runtime(queue_root, repo_root)
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    if selected_run_ids is not None and (new_matrix_sweep or legacy_sweep):
        raise ValueError("exact run ids cannot be combined with automatic sweeps")
    root = queue_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "coordinator.lock"
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy", "active": 0, "complete": 0, "failed": 0, "runner": {"status": "idle"}}

        resolved_repo = (repo_root or Path.cwd()).resolve()
        active_states = _active_states(root)
        integrity_block = _active_run_integrity_block(
            active_states,
            exact_run_ids=selected_run_ids,
        )
        if integrity_block is not None:
            return integrity_block
        new_matrix_summary: dict[str, Any] | None = None
        if new_matrix_sweep:
            try:
                new_matrix_summary = seed_new_matrix_runs(
                    resolved_repo,
                    root,
                    (new_matrix_run_root or resolved_repo / ".work/gsc-copy").resolve(),
                    min_active_runs=new_matrix_min_active_runs,
                    max_new_runs=new_matrix_max_new_runs_per_cycle,
                    max_articles_per_run=new_matrix_max_articles_per_run,
                    **({"locales": new_matrix_locales, "publisher_state_root": publisher_state_root} if new_matrix_locales is not None else {}),
                )
            except formal_runtime.RuntimeWorkBusy:
                return _capacity_stop_yield(active_states)

        legacy_summary: dict[str, Any] | None = None
        if legacy_sweep:
            if new_only:
                legacy_summary = {
                    "status": "disabled_by_new_only",
                    "created": 0,
                    "created_run_ids": [],
                }
            else:
                legacy_summary = seed_legacy_rewrite_runs(
                    resolved_repo,
                    root,
                    (legacy_state_root or resolved_repo / ".work/content-publisher").resolve(),
                    (legacy_run_root or resolved_repo / ".work/gsc-copy").resolve(),
                    max_new_runs=legacy_max_new_runs_per_cycle,
                )

        legacy_article_ids = publisher.legacy_article_ids(resolved_repo) if lane_mode else set()
        translation_replacements = (
            seed_failed_translation_replacements(
                resolved_repo,
                root,
                legacy_article_ids=legacy_article_ids,
            )
            if lane_mode and not new_only and selected_run_ids is None and policy is None
            else None
        )
        active_states = _active_states(root)
        migrated_jobs = (
            _migrate_pending_jobs(root, active_states, legacy_article_ids)
            if lane_mode and not new_only and selected_run_ids is None
            else None
        )
        if selected_run_ids is not None:
            missing = selected_run_ids - _known_run_ids(root)
            if missing:
                raise ValueError(
                    "exact run ids not found: " + ",".join(sorted(missing))
                )
            active_states = [
                state
                for state in active_states
                if str(state.get("run_id") or "") in selected_run_ids
            ]
        held_run_ids: list[str] = []
        held_reasons: dict[str, str] = {}
        if policy is not None:
            enabled = set(policy["enabled_locales"])
            dispatch_states = []
            for state in active_states:
                brief = _brief(Path(state["run_dir"]))
                mode = (state.get("identity_envelope") or {}).get("mode")
                targets = ({a["locale"] for a in brief["articles"]} if mode == "translate_existing" else
                           {(state.get("create_input") or {}).get("source", {}).get("locale", "zh-TW")})
                if not targets <= enabled:
                    held_run_ids.append(state["run_id"])
                    held_reasons[state["run_id"]] = "locale_disabled"
                elif mode == "create":
                    dispatch_states.append(state)
            try:
                held_reasons.update(publisher.locale_dispatch_holds(
                    resolved_repo, root, publisher_state_root, dispatch_states))
            except formal_runtime.RuntimeWorkBusy:
                return _capacity_stop_yield(active_states)
            held_run_ids = [state["run_id"] for state in active_states if state["run_id"] in held_reasons]
            active_states = [s for s in active_states if s["run_id"] not in held_run_ids]
        if new_only:
            states = [
                state
                for state in active_states
                if _lane_for_state_or_none(state, legacy_article_ids, root) == "new"
            ][:1]
        elif lane_mode:
            states = _select_lane_states(active_states, legacy_article_ids, root,
                **({"new_matrix_locales": new_matrix_locales} if new_matrix_locales is not None else {}))
        else:
            states = active_states[:MAX_ACTIVE_RUNS_PER_CYCLE]
        if selected_run_ids is not None and lane_mode:
            selected_state_ids = {str(state.get("run_id") or "") for state in states}
            skipped_states = [
                state
                for state in active_states
                if str(state.get("run_id") or "") not in selected_state_ids
            ]
            if skipped_states:
                return _active_run_integrity_block_summary(
                    skipped_states[0].get("run_id"),
                    len(active_states),
                )
        pending = 0
        completed = 0
        failed = 0
        cycle_failed = False
        for state in states:
            lane = _lane_for_state(state, legacy_article_ids, root) if lane_mode else None
            try:
                outcome = _advance(
                    root,
                    state,
                    tick,
                    job_queue_root=_lane_queue_root(root, lane) if lane is not None else None,
                )
            except publisher.CapacityStopHold:
                return _capacity_stop_yield(active_states)
            pending += outcome == "pending"
            completed += outcome == "complete"
            failed += outcome == "failed"
            if outcome == "failed" and not _retained_provider_job_failure(
                state, _lane_queue_root(root, lane) if lane is not None else root,
            ):
                cycle_failed = True

        runner: dict[str, str] = {"status": "idle"}
        if pending and not new_only:
            try:
                runner_kwargs = {"_coordinator_lock_fd": lock.fileno()} if process is process_once else {}
                if selected_run_ids is None:
                    runner = process(root, **runner_kwargs)
                else:
                    runner = process(root, exact_run_ids=selected_run_ids, **runner_kwargs)
            except json.JSONDecodeError:
                job_id = next(
                    (str(state["last_job_id"]) for state in states if state.get("last_job_id")),
                    "unknown",
                )
                runner = {"status": "failed", "job_id": job_id, "error_type": "JSONDecodeError"}
            if runner.get("status") == "failed":
                failed += 1
                cycle_failed = True
            elif runner.get("status") == "processed" and not lane_mode:
                retry_states = _active_states(root)
                if selected_run_ids is not None:
                    retry_states = [
                        state
                        for state in retry_states
                        if str(state.get("run_id") or "") in selected_run_ids
                    ]
                for state in retry_states[:MAX_ACTIVE_RUNS_PER_CYCLE]:
                    outcome = _advance(root, state, tick)
                    completed += outcome == "complete"
                    failed += outcome == "failed"
                    if outcome == "failed" and not _retained_provider_job_failure(state, root):
                        cycle_failed = True

        remaining_states = _active_states(root)
        if selected_run_ids is not None:
            remaining_states = [
                state
                for state in remaining_states
                if str(state.get("run_id") or "") in selected_run_ids
            ]
        runnable_remaining = (
            [
                state
                for state in remaining_states
                if _lane_for_state_or_none(state, legacy_article_ids, root) == "new"
            ]
            if new_only
            else remaining_states
        )
        summary = {
            "status": "failed" if cycle_failed else "ok",
            "active": len(runnable_remaining),
            "complete": completed,
            "failed": failed,
            "runner": runner,
            "new_matrix_sweep": new_matrix_summary,
            "legacy_sweep": legacy_summary,
        }
        if policy is not None:
            summary["held_run_ids"] = sorted(set(held_run_ids))
            summary["held_reasons"] = held_reasons
        if lane_mode:
            lane_inventory = _lane_summary(
                root,
                remaining_states,
                legacy_article_ids,
            )
            summary["lanes"] = lane_inventory
            review_rejected = _translation_review_reject_summary(
                root,
                legacy_article_ids,
                selected_run_ids,
            )
            if review_rejected["review_rejected"]:
                summary["action_required"] = review_rejected
            if translation_replacements and (
                translation_replacements.get("created", 0)
                or translation_replacements.get("skipped")
            ):
                summary["translation_replacements"] = translation_replacements
            summary["migrated_jobs"] = migrated_jobs
            if new_only:
                disabled_lanes = {
                    lane: lane_inventory[lane]
                    for lane in CONTENT_LANES
                    if lane != "new"
                }
                summary["runnable_active"] = len(runnable_remaining)
                summary["disabled_backlog"] = {
                    "active": sum(
                        inventory["active"]
                        for inventory in disabled_lanes.values()
                    ),
                    "queued": sum(
                        inventory["queued"]
                        for inventory in disabled_lanes.values()
                    ),
                    "processing": sum(
                        inventory["processing"]
                        for inventory in disabled_lanes.values()
                    ),
                    "lanes": disabled_lanes,
                }
        return summary


def _disclosure_amendment_digest(value: object) -> str:
    return hashlib.sha256(pipeline.compact_json_bytes(value)).hexdigest()


def _disclosure_amendment_plan(run_dir: Path, queue_root: Path, job_root: Path, state_root: Path) -> dict[str, Any]:
    from scripts import agy_gemini_outbox as outbox

    files = {name: (run_dir / name).read_text(encoding="utf-8") for name in (
        "brief.json", "candidate.json", "review.json", "run-evidence.json",
    )}
    for name in ("review.md", "external-review-existing.json", "review-existing-operation.json"):
        if (run_dir / name).exists():
            files[name] = (run_dir / name).read_text(encoding="utf-8")
    brief, candidate, review, evidence = (json.loads(files[name]) for name in (
        "brief.json", "candidate.json", "review.json", "run-evidence.json",
    ))
    amended = pipeline.amended_disclosure_candidate(brief, candidate)
    pipeline.validate_review(review, candidate["articles"])
    registry_text = _state_path(brief["run_id"], queue_root).read_text(encoding="utf-8")
    state = json.loads(registry_text)
    if (
        state.get("run_id") != brief["run_id"] or state.get("run_dir") != str(run_dir)
        or state.get("status") != "complete" or state.get("last_job_id") != pipeline.DISCLOSURE_AMENDMENT_OLD_JOB_ID
        or _validate_identity_envelope(state.get("identity_envelope")) != _identity_envelope_from_brief(brief)
        or state.get("result", {}).get("candidate") != str(run_dir / "candidate.json")
        or review.get("run_id") != brief["run_id"] or not publisher._review_is_clean_approve(review)
        or evidence.get("run_id") != brief["run_id"]
        or evidence.get("candidate_sha256") != _disclosure_amendment_digest(candidate)
        or evidence.get("review_sha256") != _disclosure_amendment_digest(review)
        or evidence.get("apply_executed") is not False or evidence.get("approval_created") is not False
        or (run_dir / "approval.json").exists()
    ):
        raise ValueError("disclosure amendment original registry/review/evidence mismatch")
    ledger_text = (state_root / "ledger.json").read_text(encoding="utf-8")
    ledger = json.loads(ledger_text)
    if ledger.get("schema_version") != publisher.SCHEMA_VERSION or any(
        item.get("run_id") == brief["run_id"]
        for key in ("published_runs", "rewrite_released_runs", "translation_published_runs")
        for item in ledger[key]
    ):
        raise ValueError("disclosure amendment run is published or ledger is invalid")
    request_path = job_root / "archive" / f"{state['last_job_id']}.json"
    request_text = request_path.read_text(encoding="utf-8")
    request = json.loads(request_text)
    validate_external_request(request)
    # 舊 request 採 archive 的真實 identity；JSON key order 不影響候選語意核對。
    public_candidate = json.loads(request["prompt"].split("public candidate:\n", 1)[1].split("\npublic deterministic findings:", 1)[0])
    if (
        request["job_id"] != state["last_job_id"] or request["role"] != "reviewer"
        or request["namespace"] != hashlib.sha256(brief["run_id"].encode()).hexdigest()[:24]
        or request["model"] != evidence.get("reviewer_model")
        or public_candidate != pipeline.public_model_candidate(brief, candidate)
    ):
        raise ValueError("disclosure amendment archived request identity mismatch")
    quality, uniqueness = pipeline.rewrite_aggregate_findings(brief, amended["articles"])
    if quality or uniqueness:
        raise ValueError("disclosure amendment local findings are not empty")
    new_request = outbox.build_external_request(
        namespace=request["namespace"], role="reviewer", model=request["model"],
        prompt=pipeline._reviewer_prompt(brief, amended, []), response_schema=pipeline.rewrite_external_review_schema(),
    )
    if new_request["job_id"] == request["job_id"]:
        raise ValueError("disclosure amendment reviewer identity did not change")
    return {
        "files": files, "registry": registry_text, "old_request": request_text,
        "queue_root": str(queue_root), "job_queue_root": str(job_root), "publisher_state_root": str(state_root),
        "ledger_sha256": hashlib.sha256(ledger_text.encode()).hexdigest(), "new_request": new_request,
    }


def _disclosure_amendment_context(run_dir: Path, job_root: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """任何中斷或漂移均停止；不以重跑 Writer 或還原舊 APPROVE 自動修復。"""
    snapshot = json.loads((run_dir / pipeline.DISCLOSURE_AMENDMENT_FILE).read_text(encoding="utf-8"))
    state = json.loads(_state_path(pipeline.DISCLOSURE_AMENDMENT_RUN_ID, Path(snapshot["queue_root"])).read_text(encoding="utf-8"))
    if (
        state.get("disclosure_amendment") != _disclosure_amendment_digest(snapshot)
        or state.get("last_job_id") != snapshot["new_request"]["job_id"]
        or state.get("run_id") != pipeline.DISCLOSURE_AMENDMENT_RUN_ID or state.get("run_dir") != str(run_dir)
        or job_root.resolve() != Path(snapshot["job_queue_root"])
        or (run_dir / "brief.json").read_text(encoding="utf-8") != snapshot["files"]["brief.json"]
        or (run_dir / "disclosure-amendment-review.json").read_text(encoding="utf-8") != snapshot["files"]["review.json"]
        or (job_root / "archive" / f"{pipeline.DISCLOSURE_AMENDMENT_OLD_JOB_ID}.json").read_text(encoding="utf-8") != snapshot["old_request"]
    ):
        raise ValueError("disclosure amendment history/registry drift or interrupted apply")
    brief = json.loads(snapshot["files"]["brief.json"])
    amended = pipeline.amended_disclosure_candidate(brief, json.loads(snapshot["files"]["candidate.json"]))
    candidate = json.loads((run_dir / "candidate.json").read_text(encoding="utf-8"))
    review = json.loads((run_dir / "review.json").read_text(encoding="utf-8"))
    evidence = json.loads((run_dir / "run-evidence.json").read_text(encoding="utf-8"))
    pipeline.validate_review(review, amended["articles"])
    if (
        candidate != amended or review.get("run_id") != brief["run_id"]
        or evidence.get("candidate_sha256") != _disclosure_amendment_digest(amended)
        or evidence.get("review_sha256") != _disclosure_amendment_digest(review)
        or evidence.get("disclosure_amendment") != state["disclosure_amendment"]
    ):
        raise ValueError("disclosure amendment candidate/review/evidence drift or interrupted write")
    return snapshot, brief, amended


def _disclosure_amendment_evidence(snapshot: dict[str, Any], candidate: dict[str, Any], review: dict[str, Any], *, reviewed: bool) -> dict[str, Any]:
    evidence = json.loads(snapshot["files"]["run-evidence.json"])
    evidence.update({
        "candidate_sha256": _disclosure_amendment_digest(candidate), "review_sha256": _disclosure_amendment_digest(review),
        "article_sha256": {pipeline.DISCLOSURE_AMENDMENT_ARTICLE_ID: pipeline.article_sha256(candidate["articles"][0])},
        "reviewer_approved": sum(item["verdict"] == "APPROVE" for item in review["articles"]),
        "disclosure_amendment": _disclosure_amendment_digest(snapshot),
        "closure_writer_processes": 0, "closure_reviewer_processes": int(reviewed),
        "reviewer_processes": int(evidence.get("reviewer_processes", 0)) + int(reviewed),
        **pipeline.policy_validation_evidence(candidate, []),
    })
    return evidence


def amend_disclosure_exact(
    run_dir: Path, queue_root: Path, *, job_queue_root: Path, publisher_state_root: Path,
    execute: bool = False, expected_plan_digest: str | None = None,
) -> dict[str, Any]:
    """單一 ASTRO-LOVE-01 的離線 operator 接點；預設 plan 無寫入。"""
    run_dir, queue_root, job_root, state_root = (path.resolve() for path in (run_dir, queue_root, job_queue_root, publisher_state_root))
    _validate_formal_runtime(queue_root)
    marker = run_dir / pipeline.DISCLOSURE_AMENDMENT_FILE
    if marker.exists() or (run_dir / "disclosure-amendment-review.json").exists():
        snapshot, _, _ = _disclosure_amendment_context(run_dir, job_root)
        digest = _disclosure_amendment_digest(snapshot)
        if snapshot["queue_root"] != str(queue_root) or snapshot["publisher_state_root"] != str(state_root):
            raise ValueError("disclosure amendment root identity mismatch")
        if expected_plan_digest is not None and expected_plan_digest != digest:
            raise ValueError("disclosure amendment plan CAS mismatch")
        return {"status": "already_applied", "plan_digest": digest, "reviewer_job_id": snapshot["new_request"]["job_id"]}
    snapshot = _disclosure_amendment_plan(run_dir, queue_root, job_root, state_root)
    digest = _disclosure_amendment_digest(snapshot)
    result = {"status": "planned", "plan_digest": digest, "reviewer_job_id": snapshot["new_request"]["job_id"]}
    if not execute:
        return result
    if expected_plan_digest != digest:
        raise ValueError("disclosure amendment plan CAS mismatch")
    with (queue_root / "coordinator.lock").open("a+") as lock, publisher._retry_recovery_lock(state_root, dry_run=False):
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if marker.exists() or _disclosure_amendment_plan(run_dir, queue_root, job_root, state_root) != snapshot:
            raise ValueError("disclosure amendment locked CAS mismatch")
        # 第一個變更以 rename 保存舊 review 並關閉 publisher 的入口。
        # 快照完成前，舊 candidate/evidence/request 仍留原處；禁止覆寫。
        os.replace(run_dir / "review.json", run_dir / "disclosure-amendment-review.json")
        atomic_write_json(marker, snapshot)
        state = json.loads(snapshot["registry"])
        state["status"] = "failed"
        state.pop("result", None)
        state.pop("last_job_id", None)
        _write_state(queue_root, state)
        brief = json.loads(snapshot["files"]["brief.json"])
        candidate = pipeline.amended_disclosure_candidate(brief, json.loads(snapshot["files"]["candidate.json"]))
        review = pipeline.invalid_review_payload(brief["run_id"], candidate["articles"], "disclosure_amendment_pending")
        atomic_write_json(run_dir / "review.json", review)
        atomic_write_json(run_dir / "candidate.json", candidate)
        atomic_write_json(run_dir / "run-evidence.json", _disclosure_amendment_evidence(snapshot, candidate, review, reviewed=False))
        (run_dir / "review.md").write_text(pipeline.render_review_markdown(review, candidate["articles"]), encoding="utf-8")
        state.update(status="active", disclosure_amendment=digest, last_job_id=snapshot["new_request"]["job_id"])
        _write_state(queue_root, state)
    return {**result, "status": "applied"}


def resume_run(
    run_dir: Path, queue_root: Path, *, publisher_state_root: Path | None = None,
    publisher_journal: publisher.MutationJournal | None = None,
) -> dict[str, Any]:
    brief = _brief(run_dir.resolve())
    owner_journal, publisher_state_root = _native_owner_journal(brief, publisher_state_root, publisher_journal)
    if owner_journal is not None:
        _validate_formal_runtime(queue_root)
    owner_scope = owner_journal.state_scope(publisher_state_root, blocking=True) if owner_journal else nullcontext()
    with owner_scope:
        if owner_journal is not None:
            owner_journal._acquire_state(blocking=True)
        run_scope = _run_identity_lock(str(brief["run_id"]), queue_root) if owner_journal else nullcontext()
        with run_scope:
            state = read_run_state(run_dir, queue_root)
            current_brief = _brief(run_dir.resolve())
            pipeline.validate_registered_create_input(state, current_brief)
            if owner_journal is not None:
                _assert_native_owner_available(
                    owner_journal, queue_root, publisher_state_root, current_brief,
                    exclude_run_ids=frozenset({str(state["run_id"])}),
                )
            if state.get("disclosure_amendment") or (run_dir / pipeline.DISCLOSURE_AMENDMENT_FILE).exists() or (run_dir / "disclosure-amendment-review.json").exists():
                snapshot = json.loads((run_dir / pipeline.DISCLOSURE_AMENDMENT_FILE).read_text(encoding="utf-8"))
                _disclosure_amendment_context(run_dir.resolve(), Path(snapshot["job_queue_root"]))
            if state.get("error_type") == "LocalePlanValidationError":
                state.pop("last_job_id", None)
            state["status"] = "active"
            state.pop("error_type", None)
            state.pop("error_code", None)
            state.pop("result", None)
            _write_state(queue_root.resolve(), state)
            return state


SAME_GENERATION_PLAN_RETRY_FILES = {
    "external_plan": "external-plan.json",
    "plan_operation": "plan-operation.json",
    "planning_result": "planning-result.json",
    "source_ref_map": "source-ref-map.json",
}
SAME_GENERATION_PLAN_RETRY_LANE_FILES = {
    "attempt": "lane-attempt.attempt",
    "archive": "lane-archive.json",
    "inbox": "lane-inbox.json",
}


def _file_sha256(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("same-generation locale plan retry artifact is not a regular file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def retry_same_generation_locale_plan(
    run_dir: Path,
    queue_root: Path,
    *,
    expected_run_id: str,
    generation: int,
    expected_registry_digest: str,
    expected_job_id: str,
    expected_attempt_digest: str,
    expected_archive_digest: str,
    expected_inbox_digest: str,
    expected_external_plan_digest: str,
    expected_plan_operation_digest: str,
    expected_planning_result_digest: str,
    expected_source_ref_map_digest: str,
    execute: bool = False,
) -> dict[str, Any]:
    """Quarantine a hash-bound failed same-generation locale plan cache."""
    if EXACT_RUN_ID_PATTERN.fullmatch(expected_run_id) is None or generation < 1 or JOB_ID_PATTERN.fullmatch(expected_job_id) is None:
        raise ValueError("same-generation locale plan retry identity is invalid")
    expected_digests = {"registry": expected_registry_digest, "attempt": expected_attempt_digest, "archive": expected_archive_digest, "inbox": expected_inbox_digest, "external_plan": expected_external_plan_digest, "plan_operation": expected_plan_operation_digest, "planning_result": expected_planning_result_digest, "source_ref_map": expected_source_ref_map_digest}
    if any(SHA256_PATTERN.fullmatch(digest) is None for digest in expected_digests.values()):
        raise ValueError("same-generation locale plan retry digest is invalid")
    root = queue_root.resolve()
    resolved_run_dir = run_dir.resolve(strict=True)
    gen_dir = resolved_run_dir / "generations" / f"{generation:02d}"
    quarantine = gen_dir / "planning-cache-quarantine" / expected_job_id
    receipt_path = quarantine / "retry-receipt.json"
    forbidden = ("candidate.json", "review.json", "article-operation.json", "review-operation.json", "external-review.json", "deterministic-findings.json")
    def validate_generation_boundary() -> None:
        if not gen_dir.is_dir() or (resolved_run_dir / "generations" / f"{generation + 1:02d}").exists():
            raise ValueError("same-generation locale plan retry generation boundary is invalid")
        if any((gen_dir / name).exists() for name in forbidden):
            raise ValueError("same-generation locale plan retry cannot cross writer/reviewer boundary")
    validate_generation_boundary()

    def validate_lane_job(registry: Mapping[str, Any]) -> tuple[str, Mapping[str, Path], dict[str, Any]]:
        lane = registry.get("lane")
        if lane not in CONTENT_LANES:
            raise ValueError("same-generation locale plan retry lane is invalid")
        lane_root = root / "lanes" / str(lane)
        source_paths = {"attempt": lane_root / "production-attempts" / f"{expected_job_id}.attempt", "archive": lane_root / "archive" / f"{expected_job_id}.json", "inbox": lane_root / "inbox" / f"{expected_job_id}.json"}
        quarantine_paths = {key: quarantine / name for key, name in SAME_GENERATION_PLAN_RETRY_LANE_FILES.items()}
        ambiguous = [lane_root / child / f"{expected_job_id}.json" for child in ("outbox", "processing", "failed")]
        ambiguous.append(lane_root / "outbox" / f"{expected_job_id}.json.terminalizing")
        if any(path.exists() for path in ambiguous):
            raise ValueError("same-generation locale plan retry job location is ambiguous")
        source_present = [path.exists() for path in source_paths.values()]
        quarantine_present = [path.exists() for path in quarantine_paths.values()]
        if all(source_present) and not any(quarantine_present):
            paths, status = source_paths, "SOURCE"
        elif not any(source_present) and all(quarantine_present):
            paths, status = quarantine_paths, "QUARANTINED"
        else:
            raise ValueError("same-generation locale plan retry job artifact shape differs")
        if any(_file_sha256(path) != expected_digests[key] for key, path in paths.items()):
            raise ValueError("same-generation locale plan retry job artifact digest differs")
        attempt, archive, inbox = (json.loads(paths[key].read_text(encoding="utf-8")) for key in ("attempt", "archive", "inbox"))
        if (
            attempt.get("job_id") != expected_job_id
            or attempt.get("attempt_status") != "succeeded"
            or archive.get("job_id") != expected_job_id
            or archive.get("role") != "writer"
            or inbox.get("job_id") != expected_job_id
            or archive.get("request_sha256") != inbox.get("request_sha256")
            or attempt.get("request_sha256") != archive.get("request_sha256")
        ):
            raise ValueError("same-generation locale plan retry job identity differs")
        return status, paths, {"archive": archive, "inbox": inbox, "attempt": attempt}

    def validate_generation_cache() -> tuple[str, Mapping[str, Path], dict[str, Any]]:
        source_paths = {key: gen_dir / name for key, name in SAME_GENERATION_PLAN_RETRY_FILES.items()}
        quarantine_paths = {key: quarantine / name for key, name in SAME_GENERATION_PLAN_RETRY_FILES.items()}
        source_present = [path.exists() for path in source_paths.values()]
        quarantine_present = [path.exists() for path in quarantine_paths.values()]
        if all(source_present) and not any(quarantine_present):
            paths, status = source_paths, "SOURCE"
        elif all(source_present) and all(quarantine_present) and receipt_path.is_file():
            paths, status = source_paths, "RESTORED"
        elif not any(source_present) and all(quarantine_present) and receipt_path.is_file():
            paths, status = quarantine_paths, "QUARANTINED"
        else:
            raise ValueError("same-generation locale plan retry cache shape differs")
        if any(_file_sha256(path) != expected_digests[key] for key, path in paths.items()):
            raise ValueError("same-generation locale plan retry generation artifact digest differs")
        if status == "QUARANTINED":
            existing = json.loads(receipt_path.read_text(encoding="utf-8"))
            if existing.get("action") != receipt["action"] or existing.get("run_id") != expected_run_id or existing.get("generation") != generation or existing.get("job_id") != expected_job_id or existing.get("digests") != expected_digests or existing.get("status") not in {"PREPARED", "QUARANTINED"}:
                raise ValueError("same-generation locale plan retry receipt identity differs")
        if status == "RESTORED":
            existing = json.loads(receipt_path.read_text(encoding="utf-8"))
            old_digests = existing.get("digests")
            if existing.get("action") != receipt["action"] or existing.get("run_id") != expected_run_id or existing.get("generation") != generation or existing.get("job_id") != expected_job_id or existing.get("status") not in {"PREPARED", "QUARANTINED"} or not isinstance(old_digests, dict) or any(_file_sha256(quarantine_paths[key]) != old_digests.get(key) for key in SAME_GENERATION_PLAN_RETRY_FILES):
                raise ValueError("same-generation locale plan retry receipt identity differs")
        plan_result = json.loads(paths["planning_result"].read_text(encoding="utf-8"))
        plan_operation = json.loads(paths["plan_operation"].read_text(encoding="utf-8"))
        if (
            plan_result.get("generation") != generation
            or plan_result.get("transport_status") != "EXTERNAL_PLAN_AVAILABLE"
            or plan_result.get("planning_contract_status") != "PLANNING_CONTRACT_FAILURE"
            or plan_operation.get("status") != "success"
            or plan_operation.get("role") != "writer"
        ):
            raise ValueError("same-generation locale plan retry planning artifact identity differs")
        return status, paths, plan_operation

    def validate_registry(registry: Mapping[str, Any], cache_status: str, job_status: str) -> str:
        if registry.get("run_id") != expected_run_id or registry.get("run_dir") != str(resolved_run_dir):
            raise ValueError("same-generation locale plan retry registry identity differs")
        continuation = json.loads((resolved_run_dir / "continuation" / "state.json").read_text(encoding="utf-8"))
        if continuation.get("run_id") != expected_run_id or continuation.get("status") != "active" or continuation.get("next_generation") != generation:
            raise ValueError("same-generation locale plan retry continuation state differs")
        if registry.get("status") == "failed":
            if (
                job_status != ("QUARANTINED" if cache_status == "QUARANTINED" else "SOURCE")
                or _canonical_json_file_sha256(registry) != expected_registry_digest
                or registry.get("error_type") != "LocalePlanValidationError"
                or registry.get("last_job_id") not in {expected_job_id, None}
            ):
                raise ValueError("same-generation locale plan retry registry state differs")
            return "READY_TO_EXECUTE" if cache_status != "QUARANTINED" else "READY_TO_RESUME"
        if registry.get("status") == "active" and cache_status == job_status == "QUARANTINED" and json.loads(receipt_path.read_text(encoding="utf-8")).get("selector") == {key: registry.get(key) for key in ("lane", "mode", "routing_schema_version")} and not any(key in registry for key in ("last_job_id", "error_type", "error_code", "failure_category", "result")):
            return "ALREADY_ACTIVE"
        raise ValueError("same-generation locale plan retry registry state differs")

    receipt = {"action": "retry_same_generation_locale_plan", "run_id": expected_run_id, "generation": generation, "job_id": expected_job_id, "digests": expected_digests}
    context = _run_identity_lock(expected_run_id, root) if execute else nullcontext()
    with context:
        validate_generation_boundary()
        cache_status, cache_paths, plan_operation = validate_generation_cache()
        registry = read_run_state(resolved_run_dir, root)
        job_status, job_paths, lane_job = validate_lane_job(registry)
        identity_source = "registry_last_job_id"
        if registry.get("last_job_id") is None:
            identity_hashes = [payload.get(key) for payload in (plan_operation, lane_job["archive"]) for key in ("prompt_sha256", "schema_sha256")]
            if cache_status == "QUARANTINED" or job_status != "SOURCE" or any(not isinstance(value, str) or SHA256_PATTERN.fullmatch(value) is None for value in identity_hashes) or any(plan_operation.get(key) != lane_job["archive"].get(key) for key in ("prompt_sha256", "schema_sha256")):
                raise ValueError("same-generation locale plan retry job identity differs")
            identity_source = "plan_operation_lane_residue"
        status = validate_registry(registry, cache_status, job_status)
        receipt = {**receipt, "identity_source": identity_source, "selector": {key: registry.get(key) for key in ("lane", "mode", "routing_schema_version")}}
        if status == "ALREADY_ACTIVE" or not execute:
            return {**receipt, "execute": execute, "status": status}
        quarantine.mkdir(parents=True, exist_ok=True)
        if cache_status != "QUARANTINED":
            atomic_write_json(receipt_path, {**receipt, "status": "PREPARED"})
            for key, path in cache_paths.items():
                path.replace(quarantine / SAME_GENERATION_PLAN_RETRY_FILES[key])
            for key, path in job_paths.items():
                path.replace(quarantine / SAME_GENERATION_PLAN_RETRY_LANE_FILES[key])
            atomic_write_json(receipt_path, {**receipt, "status": "QUARANTINED"})
        registry["status"] = "active"
        registry.pop("last_job_id", None)
        registry.pop("error_type", None)
        registry.pop("error_code", None)
        registry.pop("result", None)
        _write_state(root, registry)
        return {**receipt, "execute": execute, "status": "RETRY_READY", "after_digest": _canonical_json_file_sha256(read_run_state(resolved_run_dir, root))}


def reactivate_authorized_next_generation_registry(
    run_dir: Path,
    queue_root: Path,
    *,
    expected_run_id: str,
    terminal_generation: int,
    expected_registry_digest: str,
    expected_transition_digest: str,
    expected_state_after_digest: str,
    expected_next_generation: int,
    execute: bool = False,
) -> dict[str, Any]:
    """將已授權的 terminal REJECT next-generation run 重新暴露給 coordinator。"""
    if (
        EXACT_RUN_ID_PATTERN.fullmatch(expected_run_id) is None
        or terminal_generation < 1
        or expected_next_generation != terminal_generation + 1
    ):
        raise ValueError("authorized reactivation identity is invalid")
    for digest in (expected_registry_digest, expected_transition_digest, expected_state_after_digest):
        if SHA256_PATTERN.fullmatch(digest) is None:
            raise ValueError("authorized reactivation digest is invalid")
    root = queue_root.resolve()
    resolved_run_dir = run_dir.resolve(strict=True)
    transition_path = resolved_run_dir / "continuation" / f"authority-transition-{terminal_generation:02d}.json"
    state_path = resolved_run_dir / "continuation" / "state.json"
    if (resolved_run_dir / "generations" / f"{expected_next_generation:02d}").exists():
        raise ValueError("authorized reactivation target generation already exists")
    transition = json.loads(transition_path.read_text(encoding="utf-8"))
    run_state = json.loads(state_path.read_text(encoding="utf-8"))
    if (
        multilingual._json_sha256(transition) != expected_transition_digest
        or transition.get("contract") != "continuation-authority-transition"
        or transition.get("action") != "authorize_next_generation_after_reviewer_reject"
        or transition.get("run_id") != expected_run_id
        or transition.get("terminal_generation") != terminal_generation
        or transition.get("to_next_generation") != expected_next_generation
        or transition.get("state_after_sha256") != expected_state_after_digest
        or not isinstance(transition.get("state_after"), dict)
        or multilingual._json_sha256(transition["state_after"]) != expected_state_after_digest
        or multilingual._json_sha256(run_state) != expected_state_after_digest
        or run_state.get("status") != "active"
        or run_state.get("next_generation") != expected_next_generation
    ):
        raise ValueError("authorized reactivation transition identity differs")
    receipt = {
        "action": "reactivate_authorized_next_generation_registry",
        "run_id": expected_run_id,
        "terminal_generation": terminal_generation,
        "next_generation": expected_next_generation,
        "registry_digest_before": expected_registry_digest,
        "transition_digest": expected_transition_digest,
        "state_after_sha256": expected_state_after_digest,
    }
    result = {**receipt, "execute": execute}
    def selector_shape(state: Mapping[str, Any]) -> dict[str, Any]:
        return {key: state.get(key) for key in ("lane", "mode", "routing_schema_version")}

    context = _run_identity_lock(expected_run_id, root) if execute else nullcontext()
    with context:
        if (resolved_run_dir / "generations" / f"{expected_next_generation:02d}").exists():
            raise ValueError("authorized reactivation target generation already exists")
        transition = json.loads(transition_path.read_text(encoding="utf-8"))
        run_state = json.loads(state_path.read_text(encoding="utf-8"))
        if (
            multilingual._json_sha256(transition) != expected_transition_digest
            or transition.get("contract") != "continuation-authority-transition"
            or transition.get("action") != "authorize_next_generation_after_reviewer_reject"
            or transition.get("run_id") != expected_run_id
            or transition.get("terminal_generation") != terminal_generation
            or transition.get("to_next_generation") != expected_next_generation
            or transition.get("state_after_sha256") != expected_state_after_digest
            or not isinstance(transition.get("state_after"), dict)
            or multilingual._json_sha256(transition["state_after"]) != expected_state_after_digest
            or multilingual._json_sha256(run_state) != expected_state_after_digest
        ):
            raise ValueError("authorized reactivation transition identity differs")
        registry = read_run_state(resolved_run_dir, root)
        if registry.get("run_id") != expected_run_id or registry.get("run_dir") != str(resolved_run_dir):
            raise ValueError("authorized reactivation registry identity differs")
        if registry.get("status") == "active":
            stored = registry.get("authorized_next_generation_reactivation")
            if (
                isinstance(stored, dict)
                and {key: stored.get(key) for key in receipt} == receipt
                and stored.get("selector") == selector_shape(registry)
                and "result" not in registry
                and "error_type" not in registry
                and "error_code" not in registry
                and "failure_category" not in registry
                and "transport_attempts" not in registry
            ):
                return {**result, "status": "ALREADY_ACTIVE"}
            raise ValueError("authorized reactivation registry already active")
        registry_digest = _canonical_json_file_sha256(registry)
        if (
            registry_digest != expected_registry_digest
            or registry.get("status") != "complete"
            or not isinstance(registry.get("result"), dict)
            or registry["result"].get("status") != "complete"
            or registry["result"].get("run_id") != expected_run_id
        ):
            raise ValueError("authorized reactivation registry state differs")
        reactivation_receipt = {**receipt, "selector": selector_shape(registry)}
        if not execute:
            return {**reactivation_receipt, "execute": execute, "status": "READY_TO_EXECUTE"}
        registry["status"] = "active"
        registry["authorized_next_generation_reactivation"] = reactivation_receipt
        registry.pop("error_type", None)
        registry.pop("error_code", None)
        registry.pop("result", None)
        _write_state(root, registry)
        return {**reactivation_receipt, "execute": execute, "status": "REACTIVATED", "after_digest": _canonical_json_file_sha256(read_run_state(resolved_run_dir, root))}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue-root", type=Path, default=Path(".work/gemini-runner"))
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--locale-policy", type=Path)
    parser.add_argument("--new-matrix-run-root", type=Path, default=Path(".work/gsc-copy"))
    parser.add_argument("--new-matrix-sweep", action="store_true")
    parser.add_argument("--new-matrix-locales", action="append", choices=list(MATRIX_LOCALES), help="可重複指定語系；未指定沿舊中文取題")
    parser.add_argument("--publisher-state-root", type=Path)
    parser.add_argument("--new-matrix-min-active-runs", type=int, default=DEFAULT_NEW_MATRIX_MIN_ACTIVE_RUNS)
    parser.add_argument("--new-matrix-max-new-runs-per-cycle", type=int, default=DEFAULT_NEW_MATRIX_MAX_NEW_RUNS_PER_CYCLE)
    parser.add_argument("--new-matrix-max-articles-per-run", type=int, default=DEFAULT_NEW_MATRIX_MAX_ARTICLES_PER_RUN)
    parser.add_argument("--legacy-state-root", type=Path, default=Path(".work/content-publisher"))
    parser.add_argument("--legacy-run-root", type=Path, default=Path(".work/gsc-copy"))
    parser.add_argument("--legacy-sweep", action="store_true")
    parser.add_argument("--legacy-max-new-runs-per-cycle", type=int, default=DEFAULT_LEGACY_MAX_NEW_RUNS_PER_CYCLE)
    parser.add_argument("--lane-mode", action="store_true")
    subparsers = parser.add_subparsers(dest="command", required=True)
    amendment = subparsers.add_parser("amend-disclosure-exact")
    amendment.add_argument("--run-dir", type=Path, required=True)
    amendment.add_argument("--job-queue-root", type=Path, required=True)
    amendment.add_argument("--publisher-state-root", type=Path, required=True)
    amendment.add_argument("--execute", action="store_true")
    amendment.add_argument("--expected-plan-digest")
    register = subparsers.add_parser("register")
    register.add_argument("run_dir", type=Path)
    resume = subparsers.add_parser("resume")
    resume.add_argument("run_dir", type=Path)
    reactivate = subparsers.add_parser("reactivate-authorized-next-generation")
    reactivate.add_argument("run_dir", type=Path)
    reactivate.add_argument("--run-id", required=True)
    reactivate.add_argument("--terminal-generation", type=int, required=True)
    reactivate.add_argument("--expected-registry-digest", required=True)
    reactivate.add_argument("--expected-transition-digest", required=True)
    reactivate.add_argument("--expected-state-after-digest", required=True)
    reactivate.add_argument("--expected-next-generation", type=int, required=True)
    reactivate.add_argument("--execute", action="store_true")
    retry_plan = subparsers.add_parser("retry-same-generation-locale-plan")
    retry_plan.add_argument("run_dir", type=Path)
    retry_plan.add_argument("--run-id", required=True)
    retry_plan.add_argument("--generation", type=int, required=True)
    retry_plan.add_argument("--expected-job-id", required=True)
    for name in ("registry", "attempt", "archive", "inbox", "external-plan", "plan-operation", "planning-result", "source-ref-map"):
        retry_plan.add_argument(f"--expected-{name}-digest", required=True)
    retry_plan.add_argument("--execute", action="store_true")
    status = subparsers.add_parser("status")
    status.add_argument("run_dir", type=Path)
    terminalize = subparsers.add_parser("terminalize-pending")
    terminalize.add_argument("run_dir", type=Path)
    terminalize.add_argument("--job-queue-root", type=Path, required=True)
    terminalize.add_argument("--lane", choices=CONTENT_LANES, required=True)
    terminalize.add_argument("--run-id", required=True)
    terminalize.add_argument("--job-id", required=True)
    terminalize.add_argument("--request-sha256", required=True)
    terminalize.add_argument("--model", required=True)
    terminalize.add_argument("--role", choices=("writer", "reviewer"), required=True)
    terminalize.add_argument("--transport-attempt", type=int, required=True)
    terminalize.add_argument(
        "--reason",
        choices=sorted(OPERATOR_TERMINALIZATION_REASONS),
        required=True,
    )
    terminalize.add_argument("--execute", action="store_true")
    dangling = subparsers.add_parser("terminalize-dangling-active")
    dangling.add_argument("--run-id", required=True)
    dangling.add_argument("--expected-registry-digest", required=True)
    dangling.add_argument("--expected-run-dir", type=Path, required=True)
    dangling.add_argument(
        "--reason",
        choices=sorted(DANGLING_ACTIVE_TERMINALIZATION_REASONS),
        required=True,
    )
    dangling.add_argument("--execute", action="store_true")
    stale_success = subparsers.add_parser("terminalize-stale-succeeded-writer")
    stale_success.add_argument("run_dir", type=Path)
    stale_success.add_argument("--job-queue-root", type=Path, required=True)
    stale_success.add_argument("--lane", choices=CONTENT_LANES, required=True)
    stale_success.add_argument("--run-id", required=True)
    stale_success.add_argument("--job-id", required=True)
    for name in ("request", "prompt", "schema", "result"):
        stale_success.add_argument(f"--{name}-sha256", required=True)
    for name in ("registry", "writer-operation", "attempt", "inbox", "archive"):
        stale_success.add_argument(f"--expected-{name}-digest", required=True)
    stale_success.add_argument(
        "--reason",
        choices=sorted(STALE_SUCCEEDED_WRITER_TERMINALIZATION_REASONS),
        required=True,
    )
    stale_success.add_argument("--execute", action="store_true")
    replacement = subparsers.add_parser("replace-failed-external-job")
    replacement.add_argument("run_dir", type=Path)
    replacement.add_argument("--job-queue-root", type=Path, required=True)
    replacement.add_argument("--lane", choices=CONTENT_LANES, required=True)
    replacement.add_argument("--run-id", required=True)
    replacement.add_argument("--job-id", required=True)
    replacement.add_argument("--request-sha256", required=True)
    replacement.add_argument("--namespace", required=True)
    replacement.add_argument("--correlation-id", required=True)
    replacement.add_argument("--failure-category")
    replacement.add_argument("--error-code")
    replacement.add_argument("--authority-digest", required=True)
    replacement.add_argument("--pending-writer-lite-retry", action="store_true")
    replacement.add_argument("--resume-replacement", action="store_true")
    replacement.add_argument(
        "--local-preflight-reason",
        choices=sorted(FAILED_REPLACEMENT_RESUME_PREFLIGHT_REASONS),
    )
    replacement.add_argument("--plan-only", action="store_true")
    replacement.add_argument("--execute", action="store_true")
    exact_replacement = subparsers.add_parser("replace-failed-translation-run")
    exact_replacement.add_argument("--run-id", required=True)
    exact_replacement.add_argument("--expected-registry-digest", required=True)
    exact_replacement.add_argument("--expected-run-dir", type=Path, required=True)
    exact_mode = exact_replacement.add_mutually_exclusive_group(required=True)
    exact_mode.add_argument("--plan-only", action="store_true")
    exact_mode.add_argument("--execute", action="store_true")
    reconcile_identity = subparsers.add_parser("reconcile-translation-replacement-identity")
    reconcile_identity.add_argument("--source-run-id", required=True)
    reconcile_identity.add_argument("--target-run-id", required=True)
    reconcile_identity.add_argument("--target-registry-relative-path", required=True)
    reconcile_identity.add_argument("--expected-target-registry-digest", required=True)
    reconcile_identity.add_argument("--expected-target-run-dir", type=Path, required=True)
    reconcile_identity.add_argument("--publisher-state-root", type=Path, required=True)
    reconcile_identity.add_argument("--article-id", required=True)
    reconcile_identity.add_argument("--lane", choices=("i18n-new", "i18n-rewrite"), required=True)
    reconcile_identity.add_argument("--reason", choices=sorted(multilingual.TRANSLATION_REPLACEMENT_REASONS), required=True)
    reconcile_mode = reconcile_identity.add_mutually_exclusive_group(required=True)
    reconcile_mode.add_argument("--plan-only", action="store_true")
    reconcile_mode.add_argument("--execute", action="store_true")
    campaign = subparsers.add_parser("dry-run-campaign")
    campaign.add_argument("--campaign-version", required=True)
    campaign.add_argument("--state-root", type=Path, default=Path(".work/content-publisher"))
    campaign.add_argument("--locale", action="append", choices=sorted(multilingual.SUPPORTED_LOCALES))
    campaign.add_argument("--output", type=Path)
    cycle = subparsers.add_parser("cycle")
    cycle.add_argument("--exact-run-id", action="append")
    return parser.parse_args()


@formal_runtime.with_runtime_work_lease
def main() -> int:
    args = parse_args()
    publisher.resolve_locale_policy((getattr(args, "repo_root", None) or Path.cwd()).resolve())
    if getattr(args, "locale_policy", None) is not None:
        repo = args.repo_root.resolve()
        publisher_policy_path = args.locale_policy if args.locale_policy.is_absolute() else repo / args.locale_policy
        os.environ["PANTHEON_CONTENT_LOCALE_POLICY_FILE"] = str(publisher_policy_path)
        publisher.resolve_locale_policy(repo)

    queue_root = args.queue_root.resolve()
    if args.command == "register":
        result = register_run(args.run_dir, queue_root)
    elif args.command == "resume":
        result = resume_run(args.run_dir, queue_root)
    elif args.command == "reactivate-authorized-next-generation":
        result = reactivate_authorized_next_generation_registry(
            args.run_dir,
            queue_root,
            expected_run_id=args.run_id,
            terminal_generation=args.terminal_generation,
            expected_registry_digest=args.expected_registry_digest,
            expected_transition_digest=args.expected_transition_digest,
            expected_state_after_digest=args.expected_state_after_digest,
            expected_next_generation=args.expected_next_generation,
            execute=args.execute,
        )
    elif args.command == "retry-same-generation-locale-plan":
        try:
            digest_args = {f"expected_{key}_digest": getattr(args, f"expected_{key}_digest") for key in ("registry", "attempt", "archive", "inbox", "external_plan", "plan_operation", "planning_result", "source_ref_map")}
            result = retry_same_generation_locale_plan(args.run_dir, queue_root, expected_run_id=args.run_id, generation=args.generation, expected_job_id=args.expected_job_id, execute=args.execute, **digest_args)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "amend-disclosure-exact":
        result = amend_disclosure_exact(
            args.run_dir, queue_root, job_queue_root=args.job_queue_root,
            publisher_state_root=args.publisher_state_root, execute=args.execute,
            expected_plan_digest=args.expected_plan_digest,
        )
    elif args.command == "status":
        result = read_run_state(args.run_dir, queue_root)
    elif args.command == "terminalize-pending":
        try:
            result = terminalize_pending_job(
                args.run_dir,
                queue_root,
                job_queue_root=args.job_queue_root,
                lane=args.lane,
                expected_run_id=args.run_id,
                job_id=args.job_id,
                request_sha256=args.request_sha256,
                model=args.model,
                role=args.role,
                transport_attempt=args.transport_attempt,
                reason=args.reason,
                execute=args.execute,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "terminalize-dangling-active":
        try:
            result = terminalize_dangling_active_run(
                queue_root,
                expected_run_id=args.run_id,
                expected_registry_digest=args.expected_registry_digest,
                expected_run_dir=args.expected_run_dir,
                reason=args.reason,
                execute=args.execute,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "terminalize-stale-succeeded-writer":
        try:
            result = terminalize_stale_succeeded_writer(
                args.run_dir,
                queue_root,
                job_queue_root=args.job_queue_root,
                lane=args.lane,
                expected_run_id=args.run_id,
                expected_job_id=args.job_id,
                expected_request_sha256=args.request_sha256,
                expected_prompt_sha256=args.prompt_sha256,
                expected_schema_sha256=args.schema_sha256,
                expected_result_sha256=args.result_sha256,
                expected_registry_digest=args.expected_registry_digest,
                expected_writer_operation_digest=args.expected_writer_operation_digest,
                expected_attempt_digest=args.expected_attempt_digest,
                expected_inbox_digest=args.expected_inbox_digest,
                expected_archive_digest=args.expected_archive_digest,
                reason=args.reason,
                execute=args.execute,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "replace-failed-external-job":
        try:
            result = replace_failed_external_job(
                args.run_dir,
                queue_root,
                job_queue_root=args.job_queue_root,
                lane=args.lane,
                expected_run_id=args.run_id,
                source_job_id=args.job_id,
                request_sha256=args.request_sha256,
                namespace=args.namespace,
                correlation_id=args.correlation_id,
                failure_category=args.failure_category,
                error_code=args.error_code,
                authority_digest=args.authority_digest,
                pending_writer_lite_retry=args.pending_writer_lite_retry,
                resume_replacement=args.resume_replacement,
                local_preflight_reason=args.local_preflight_reason,
                plan_only=args.plan_only,
                execute=args.execute,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "replace-failed-translation-run":
        try:
            result = replace_failed_translation_run_exact(
                args.repo_root, queue_root, expected_run_id=args.run_id,
                expected_registry_digest=args.expected_registry_digest,
                expected_run_dir=args.expected_run_dir, execute=args.execute,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            return 0
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "reconcile-translation-replacement-identity":
        try:
            result = reconcile_translation_replacement_identity(
                queue_root,
                source_run_id=args.source_run_id,
                target_run_id=args.target_run_id,
                target_registry_relative_path=args.target_registry_relative_path,
                expected_target_registry_digest=args.expected_target_registry_digest,
                expected_target_run_dir=args.expected_target_run_dir,
                publisher_state_root=args.publisher_state_root,
                article_id=args.article_id,
                lane=args.lane,
                reason=args.reason,
                execute=args.execute,
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            return 0
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            print(json.dumps({"status": "rejected", "error": str(error)}, ensure_ascii=False))
            return 1
    elif args.command == "dry-run-campaign":
        result = build_campaign_dry_run_workset(
            args.repo_root.resolve(),
            queue_root,
            args.state_root.resolve(),
            campaign_version=args.campaign_version,
            locales=args.locale or TRANSLATION_LOCALES,
        )
        if args.output is not None:
            output = args.output.resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
    else:
        result = cycle_once(
            queue_root,
            repo_root=args.repo_root,
            new_matrix_sweep=args.new_matrix_sweep,
            **({"new_matrix_locales": args.new_matrix_locales,
                "publisher_state_root": args.publisher_state_root.resolve() if args.publisher_state_root else None}
               if getattr(args, "new_matrix_locales", None) is not None else {}),
            new_matrix_run_root=args.new_matrix_run_root,
            new_matrix_min_active_runs=args.new_matrix_min_active_runs,
            new_matrix_max_new_runs_per_cycle=args.new_matrix_max_new_runs_per_cycle,
            new_matrix_max_articles_per_run=args.new_matrix_max_articles_per_run,
            legacy_sweep=args.legacy_sweep,
            legacy_state_root=args.legacy_state_root,
            legacy_run_root=args.legacy_run_root,
            legacy_max_new_runs_per_cycle=args.legacy_max_new_runs_per_cycle,
            lane_mode=args.lane_mode,
            new_only=_new_only_enabled(),
            exact_run_ids=args.exact_run_id,
        )
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
