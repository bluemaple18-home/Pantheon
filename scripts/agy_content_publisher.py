#!/usr/bin/env python3
"""發布已通過 Gemini Reviewer 的文章 run。"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import functools
import hashlib
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_create_redraft as create_redraft
from scripts import agy_gemini_outbox as gemini_outbox
from scripts import agy_seo_copy_pipeline as pipeline
from scripts import pantheon_content_runtime_manifest as formal_runtime
from scripts import pantheon_content_capacity_guard as capacity_guard
from scripts import pantheon_pages_deploy as pages_deploy
from scripts.pantheon_locales import MATRIX_LOCALES, NATIVE_LOCALES
from scripts.pantheon_runtime_fs_authority import (
    FilesystemAuthorityError,
    OperationTraceRecorder,
    TrustedSandboxDirectoryAuthority,
    summarize_operation_trace,
)


SCHEMA_VERSION = 1
RUNTIME_MANIFEST_SCHEMA_VERSION = 1
DEFAULT_MAX_RUNS = 3
CONTINUOUS_LANES = ("new", "i18n-new", "rewrite", "i18n-rewrite")
CONTINUOUS_DAILY_MAX_ARTICLES = 300
CONTINUOUS_TIMEZONE = ZoneInfo("Asia/Taipei")
PUBLISHER_ID = "agy-content-publisher"
# 協調器與寫手取 state 鎖都會排隊等（blocking=True），只有發文機搶不到就放棄，
# 於是協調器長輪工作期間的每個 60 秒 tick 幾乎必定回 busy。改為有界等待：
# 單次最多 STATE_LOCK_WAIT_SECONDS，整個行程最多 STATE_LOCK_WAIT_BUDGET_SECONDS，
# 用完仍回原本的 busy，不改成無限等待。上限必須遠小於守門員停線／回滾的
# RECOVERY_SHUTDOWN_TIMEOUT_SECONDS=30，並為 300 秒上下版預算留餘裕。
STATE_LOCK_WAIT_SECONDS = 20.0
STATE_LOCK_WAIT_BUDGET_SECONDS = 60.0
STATE_LOCK_WAIT_POLL_SECONDS = 1.0
_STATE_LOCK_WAIT_SPENT = 0.0


def _state_lock_wait_remaining() -> float:
    """本行程還能用來等 state 鎖的秒數。"""
    return max(0.0, STATE_LOCK_WAIT_BUDGET_SECONDS - _STATE_LOCK_WAIT_SPENT)


def _state_lock_wait_spend(seconds: float) -> None:
    global _STATE_LOCK_WAIT_SPENT
    _STATE_LOCK_WAIT_SPENT += max(0.0, seconds)
LEGACY_ARTICLE_COUNT_CUTOFF = 353
LEGACY_CUTOFF_REASON = "articles present before automated Gemini publisher v0.3.1 / harness-new-*"
GitRunner = Callable[[Path, list[str], str | None], str]
RUNTIME_ARTIFACT_PATHS = (
    "artifacts/fortune_council/content_seo_execution/evidence/scale_clusters/cluster_plan.md",
    "artifacts/fortune_council/content_seo_execution/evidence/content_matrix_v2/content-matrix-v2.json",
    "artifacts/fortune_council/four_lane_runtime_execution/PANTHEON-G8-RELEASE-STATE-CONTRACT-V1-20260821.md",
    "artifacts/fortune_council/four_lane_runtime_execution/PANTHEON-G8-TRANSITION-EDGE-MAP-V1-20260821.md",
)
TRANSACTION_RUNTIME_PATHS = (
    "config/agy_content_locale_policy.json",
    "app/core/article_publication_policy_v2.json",
    "scripts/agy_content_publisher.py",
    "scripts/pantheon_pages_deploy.py",
    "scripts/agy_seo_copy_pipeline.py",
    "scripts/agy_multilingual_pipeline.py",
    "scripts/pantheon_locales.py",
    "app/web/static/site-locales.js",
    "scripts/prerender_article_shells.py",
    "scripts/generate_feed.py",
    "scripts/agy_create_redraft.py",
    "scripts/agy_gemini_coordinator.py",
    "scripts/agy_gemini_outbox.py",
    "config/agy_create_redraft_20261206.json",
    "pnpm-lock.yaml",
    "uv.lock",
    *RUNTIME_ARTIFACT_PATHS,
)
_TRANSACTION_RUNTIME_AUTHORITY: ContextVar[tuple[Path, Path] | None] = ContextVar(
    "publisher_transaction_runtime_authority",
    default=None,
)
@dataclass(frozen=True)
class _StoppedExactPublication:
    actor: Path
    queue: Path
    state: Path
    run_id: str
    head: str
    digest: str
    receipt: Path
    receipt_sha256: str


_STOPPED_EXACT: ContextVar[_StoppedExactPublication | None] = ContextVar("stopped_exact_publish", default=None)
# 只有寫手自己的一輪可以短暫排隊；協調器握著 coordinator.lock，不得在其中等 publisher 鎖。
_DISPATCH_MAY_WAIT: ContextVar[bool] = ContextVar("dispatch_may_wait", default=False)


def _capacity_stop_check() -> Callable[[], None]:
    """停線指定發文（--all-stop-receipt）本來就在 STOPPING 下執行，其授權由收據把關，不適用待停機讓路檢查。"""
    if _STOPPED_EXACT.get() is not None:
        return lambda: None
    return formal_runtime._assert_capacity_stop_not_pending

PROJECT_PYTHON_COMMAND = [
    os.environ.get("PANTHEON_RUNTIME_UV_EXECUTABLE", "uv"),
    "run",
    "--frozen",
    "python",
]
TEST_COMMAND = [
    *PROJECT_PYTHON_COMMAND,
    "-m",
    "pytest",
    "tests/test_web.py",
    "tests/test_agy_seo_copy_pipeline.py",
    "tests/test_agy_multilingual_pipeline.py",
    "tests/test_release_record.py",
    "tests/test_article_hub_load.py",
    "tests/test_create_redraft_publication.py",
    "-q",
]
PREFLIGHT_TEST_COMMAND = [
    *PROJECT_PYTHON_COMMAND,
    "-m",
    "pytest",
    "tests/test_web.py::test_cloudflare_pages_wildcard_rewrite_uses_prerendered_product_hubs",
    "tests/test_web.py::test_tarot_hub_reading_guide_is_scanable",
    "tests/test_web.py::test_public_articles_follow_latest_publication_standard",
    "-q",
]
SUCCESS_STATUSES = {
    "PUBLISHED",
    "PUBLISHED_REWRITE",
    "PUBLISHED_TRANSLATION",
    "idle",
    "idle_rejects_only",
    "busy",
    "dry-run",
    "policy_rejected",
}
RETRY_DELAY_SECONDS = 300
MAX_RETRY_ATTEMPTS = 3
REVIEWER_QUARANTINE_REASON = "reviewer did not cleanly approve every article"
PRERENDER_TIMEOUT_SECONDS = 300
PUBLISHER_LOG_MAX_BYTES = 32 * 1024 * 1024
PUBLISHER_LOG_RETAIN_BYTES = 4 * 1024 * 1024
EXACT_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RECEIPT_CAPABILITY_ORDINALS = {
    "select": 3,
    "publish": 4,
    "transaction": 5,
    "tag": 6,
    "push": 7,
}
RECEIPT_CONTEXT_KEYS = frozenset(
    {
        "execution_line_id",
        "correlation_id",
        "actor_identity",
        "runtime_identity_digest",
        "input_digest",
        "evidence_root",
        "positive_evidence",
        "negative_evidence",
        "push_mode",
        "tag_mode",
        "canary_created",
        "production_mutation",
    }
)
RECEIPT_CALLER_VERDICT_KEYS = frozenset({"status", "verdict", "ready", "valid"})
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
SEMVER_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)")


@dataclass(frozen=True)
class ReleaseNamespacePlan:
    base_version: str
    selected_version: str
    selected_tag: str
    occupied_versions: tuple[str, ...]
    local_tags: tuple[str, ...]
    remote_tags: tuple[str, ...]

    def receipt(self) -> dict[str, object]:
        return {
            "base_version": self.base_version,
            "selected_version": self.selected_version,
            "selected_tag": self.selected_tag,
            "occupied_versions": list(self.occupied_versions),
            "local_tags": list(self.local_tags),
            "remote_tags": list(self.remote_tags),
        }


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


def _exact_publish_lane(
    queue_root: Path, state_root: Path, selected: frozenset[str] | None,
    max_runs: int, phase: str | None = None,
) -> str | None:
    """沿既有 exact 選取解析唯一 lane；普通 batch 不改變。"""
    if selected is None:
        return None
    if len(selected) != 1 or type(max_runs) is not int or max_runs != 1:
        raise PublishBlocked("exact canary requires one run and max_runs=1")
    paths = _selected_run_files(queue_root, state_root, phase or "create", selected)
    if len(paths) != 1:
        raise PublishBlocked("exact canary run identity is missing or ambiguous")
    try:
        state = _read_json(paths[0])
        run_dir = Path(state["run_dir"])
        candidate = _read_json(Path((state.get("result") or {}).get("candidate") or run_dir / "candidate.json"))
        mode = candidate.get("mode")
        lane = {"create": "create", "rewrite_existing_body": "rewrite", "translate_existing": "translation"}.get(mode)
        if lane is None or candidate.get("run_id") != state["run_id"]:
            raise PublishBlocked("exact canary mode or run identity is invalid")
        brief_path = run_dir / "brief.json"
        if brief_path.exists():
            brief = _read_json(brief_path)
            if brief.get("mode") != mode or brief.get("run_id") != state["run_id"]:
                raise PublishBlocked("exact canary lane identity is ambiguous")
        if phase is not None and phase != lane:
            raise PublishBlocked("exact canary selected a different lane")
        return lane
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PublishBlocked("exact canary identity contract is incomplete") from error


def _exact_article_identity(ready: list[tuple], phase: str, selected: frozenset[str]) -> bytes:
    """保留完整候選 bytes 與操作身份；重複文章不去重。"""
    if len(ready) != 1 or str(ready[0][0]["run_id"]) not in selected:
        raise PublishBlocked("exact canary requires exactly one ready run")
    candidate = ready[0][2] if phase == "translation" else ready[0][1]
    articles = candidate.get("articles")
    if not isinstance(articles, list) or len(articles) != 1:
        raise PublishBlocked("exact canary requires exactly one article operation")
    article = articles[0]
    article_id = article.get("id") if phase == "create" else article.get("article_id")
    locale = article.get("locale") if phase == "translation" else None
    if not article_id or (phase == "translation" and not locale):
        raise PublishBlocked("exact canary article identity is incomplete")
    return pipeline.compact_json_bytes([phase, ready[0][0]["run_id"], article_id, locale, candidate])


def release_git_plan(version: str) -> dict[str, list[str]]:
    """回傳正式 release 的 tag/push 命令；只建 plan，不執行 mutation。"""
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        raise PublishBlocked("release version is invalid")
    return {
        "tag": ["tag", "-a", f"v{version}", "-m", f"Pantheon content release v{version}"],
        "push": ["push", "--atomic", "origin", "HEAD:main", f"v{version}"],
    }


def _runtime_identity_digest_for_trace(runtime_receipt: dict[str, Any] | None) -> str:
    if not isinstance(runtime_receipt, dict) or runtime_receipt.get("status") != "PASS":
        raise PublishBlocked("publisher runtime identity receipt is required")
    digest = runtime_receipt.get("runtime_identity_digest")
    if type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise PublishBlocked("publisher runtime identity receipt is invalid")
    return digest


def _compact_json_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _receipt_identifier(value: object, field: str) -> str:
    if type(value) is not str:
        raise PublishBlocked(f"publisher receipt {field} must be a string")
    if not value or value.strip() != value:
        raise PublishBlocked(f"publisher receipt {field} must be non-blank")
    return value


def _receipt_digest(value: object, field: str) -> str:
    if type(value) is not str or SHA256_PATTERN.fullmatch(value) is None:
        raise PublishBlocked(f"publisher receipt {field} must be a sha256 digest")
    return value


def _receipt_evidence_identifier(value: object, field: str) -> str:
    identifier = _receipt_identifier(value, field)
    if (
        identifier.startswith("/")
        or "\\" in identifier
        or "//" in identifier
        or ":" in identifier
    ):
        raise PublishBlocked(f"publisher receipt {field} must be artifact-relative")
    parts = identifier.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise PublishBlocked(f"publisher receipt {field} must not traverse")
    return identifier


def _publisher_receipt_context(
    raw_context: Mapping[str, Any] | None,
    *,
    sandbox_root: Path,
) -> dict[str, Any] | None:
    if raw_context is None:
        return None
    if not isinstance(raw_context, Mapping) or any(type(key) is not str for key in raw_context):
        raise PublishBlocked("publisher receipt context must be an object")
    evidence_root_value = raw_context.get("evidence_root")
    if type(evidence_root_value) is not str:
        raise PublishBlocked("publisher receipt evidence root must be a string")
    evidence_root = _require_sandbox_descendant(
        sandbox_root,
        Path(evidence_root_value),
        "receipt evidence root",
    )
    positive_evidence = _receipt_evidence_identifier(
        raw_context.get("positive_evidence"),
        "positive_evidence",
    )
    negative_evidence = _receipt_evidence_identifier(
        raw_context.get("negative_evidence"),
        "negative_evidence",
    )
    if positive_evidence == negative_evidence:
        raise PublishBlocked("publisher receipt evidence identifiers must be distinct")
    return {
        "execution_line_id": _receipt_identifier(
            raw_context.get("execution_line_id"),
            "execution_line_id",
        ),
        "correlation_id": raw_context.get("correlation_id"),
        "actor_identity": _receipt_identifier(
            raw_context.get("actor_identity"),
            "actor_identity",
        ),
        "runtime_identity_digest": raw_context.get("runtime_identity_digest"),
        "input_digest": _receipt_digest(raw_context.get("input_digest"), "input_digest"),
        "evidence_root": evidence_root,
        "positive_evidence": positive_evidence,
        "negative_evidence": negative_evidence,
        "raw_context": raw_context,
    }


def _validate_publisher_receipt_context_policy(
    receipt_context: dict[str, Any],
    *,
    capability: str,
    correlation_id: str,
    runtime_identity_digest: str,
) -> None:
    raw_context = receipt_context["raw_context"]
    if RECEIPT_CALLER_VERDICT_KEYS.intersection(raw_context):
        raise PublishBlocked("publisher receipt context contains caller verdict")
    unknown_keys = set(raw_context) - RECEIPT_CONTEXT_KEYS
    if unknown_keys:
        raise PublishBlocked("publisher receipt context contains unknown keys")
    context_correlation = raw_context.get("correlation_id")
    if context_correlation is not None and context_correlation != correlation_id:
        raise PublishBlocked("publisher receipt correlation identity drift")
    context_runtime_digest = raw_context.get("runtime_identity_digest")
    if (
        context_runtime_digest is not None
        and context_runtime_digest != runtime_identity_digest
    ):
        raise PublishBlocked("publisher receipt runtime identity drift")
    if raw_context.get("canary_created") not in {None, False}:
        raise PublishBlocked("publisher receipt canary authority is not allowed")
    if raw_context.get("production_mutation") not in {None, False}:
        raise PublishBlocked("publisher receipt production mutation is not allowed")
    if capability == "tag" and raw_context.get("tag_mode") not in {
        None,
        "injected-git-dry-run",
    }:
        raise PublishBlocked("publisher receipt tag mode must be dry-run")
    if capability == "push" and raw_context.get("push_mode") not in {
        None,
        "injected-git-dry-run",
    }:
        raise PublishBlocked("publisher receipt push mode must be dry-run")


def _write_receipt_evidence(
    *,
    sandbox_root: Path,
    receipt_context: dict[str, Any],
    identifier: str,
    payload: dict[str, Any],
) -> None:
    evidence_root = receipt_context["evidence_root"]
    evidence_path = evidence_root / identifier
    evidence_path = _require_sandbox_descendant(
        sandbox_root,
        evidence_path,
        "receipt evidence path",
    )
    relative = evidence_path.relative_to(sandbox_root)
    with TrustedSandboxDirectoryAuthority(sandbox_root) as sandbox_authority:
        fd = sandbox_authority.open_file(
            relative,
            flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            mode=0o600,
        )
        try:
            os.write(
                fd,
                (
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        indent=2,
                    )
                    + "\n"
                ).encode("utf-8"),
            )
        finally:
            os.close(fd)


def _receipt_positive_payload(
    *,
    receipt_context: dict[str, Any],
    capability: str,
    correlation_id: str,
    runtime_identity_digest: str,
    boundary_result: dict[str, Any],
    output_digest: str,
) -> dict[str, Any]:
    sandbox_root = receipt_context["evidence_root"].parent

    def artifact_value(value: Any) -> Any:
        if isinstance(value, list):
            return [artifact_value(item) for item in value]
        if isinstance(value, dict):
            return {key: artifact_value(item) for key, item in value.items()}
        if isinstance(value, str) and value.startswith("/"):
            try:
                return Path(value).resolve(strict=False).relative_to(sandbox_root).as_posix()
            except ValueError:
                return "<outside-sandbox-path-redacted>"
        return value

    return {
        "schema_version": SCHEMA_VERSION,
        "capability": capability,
        "entrypoint": boundary_result["entrypoint"],
        "execution_line_id": receipt_context["execution_line_id"],
        "correlation_id": correlation_id,
        "actor_identity": receipt_context["actor_identity"],
        "runtime_identity_digest": runtime_identity_digest,
        "input_digest": receipt_context["input_digest"],
        "output_digest": output_digest,
        "outcome": "PASS",
        "stable_reason": "publisher_capability_passed",
        "operation_trace_digest": boundary_result["operation_trace_digest"],
        "production_mutation": False,
        "capability_boundary": {
            "boundary_status": boundary_result["boundary_status"],
            "called_entrypoints": boundary_result["called_entrypoints"],
            "git_trace": artifact_value(boundary_result["git_trace"]),
            "run_ids": boundary_result["run_ids"],
        },
    }


def _record_positive_receipt_step(
    *,
    sandbox_root: Path,
    receipt_context: dict[str, Any],
    capability: str,
    correlation_id: str,
    runtime_identity_digest: str,
    boundary_result: dict[str, Any],
) -> dict[str, Any]:
    trace_summary = summarize_operation_trace(boundary_result["operation_trace"])
    digest_material = {
        "capability": capability,
        "input_digest": receipt_context["input_digest"],
        "boundary_status": boundary_result["boundary_status"],
        "called_entrypoints": boundary_result["called_entrypoints"],
        "run_ids": boundary_result["run_ids"],
        "production_mutation": boundary_result["production_mutation"],
        "sandbox_mutation": boundary_result["sandbox_mutation"],
        "trace_summary": trace_summary,
    }
    output_digest = _compact_json_digest(digest_material)
    payload = _receipt_positive_payload(
        receipt_context=receipt_context,
        capability=capability,
        correlation_id=correlation_id,
        runtime_identity_digest=runtime_identity_digest,
        boundary_result=boundary_result,
        output_digest=output_digest,
    )
    _write_receipt_evidence(
        sandbox_root=sandbox_root,
        receipt_context=receipt_context,
        identifier=receipt_context["positive_evidence"],
        payload=payload,
    )
    return {
        "capability": capability,
        "ordinal": RECEIPT_CAPABILITY_ORDINALS[capability],
        "entrypoint": boundary_result["entrypoint"],
        "input_digest": receipt_context["input_digest"],
        "output_digest": output_digest,
        "execution_line_id": receipt_context["execution_line_id"],
        "correlation_id": correlation_id,
        "actor_identity": receipt_context["actor_identity"],
        "runtime_identity_digest": runtime_identity_digest,
        "positive_evidence": receipt_context["positive_evidence"],
        "negative_evidence": receipt_context["negative_evidence"],
        "positive_outcome": "PASS",
        "negative_outcome": "BLOCKED",
    }


def _record_blocked_receipt_evidence_or_fail(
    *,
    sandbox_root: Path,
    receipt_context: dict[str, Any] | None,
    capability: str,
    correlation_id: str,
    runtime_identity_digest: str | None,
    error: Exception,
) -> None:
    try:
        _record_blocked_receipt_evidence(
            sandbox_root=sandbox_root,
            receipt_context=receipt_context,
            capability=capability,
            correlation_id=correlation_id,
            runtime_identity_digest=runtime_identity_digest,
            error=error,
        )
    except Exception as write_error:
        write_error.__context__ = error
        raise PublishBlocked(
            "publisher blocked receipt evidence write failed: "
            f"{type(write_error).__name__}: {write_error}; "
            f"original blocked reason: {error}"
        ) from write_error


def _record_blocked_receipt_evidence(
    *,
    sandbox_root: Path,
    receipt_context: dict[str, Any] | None,
    capability: str,
    correlation_id: str,
    runtime_identity_digest: str | None,
    error: Exception,
) -> None:
    if receipt_context is None:
        return
    digest_material = {
        "capability": capability,
        "input_digest": receipt_context["input_digest"],
        "error_type": type(error).__name__,
        "stable_reason": str(error),
    }
    payload = {
        "schema_version": SCHEMA_VERSION,
        "capability": capability,
        "entrypoint": "scripts.agy_content_publisher:formal_capability_preflight",
        "execution_line_id": receipt_context["execution_line_id"],
        "correlation_id": correlation_id,
        "actor_identity": receipt_context["actor_identity"],
        "runtime_identity_digest": runtime_identity_digest or "",
        "input_digest": receipt_context["input_digest"],
        "output_digest": _compact_json_digest(digest_material),
        "outcome": "BLOCKED",
        "stable_reason": str(error),
        "error_type": type(error).__name__,
        "production_mutation": False,
    }
    _write_receipt_evidence(
        sandbox_root=sandbox_root,
        receipt_context=receipt_context,
        identifier=receipt_context["negative_evidence"],
        payload=payload,
    )


def _require_sandbox_descendant(
    sandbox_root: Path,
    candidate: Path,
    label: str,
) -> Path:
    if not candidate.is_absolute():
        raise PublishBlocked(f"publisher {label} must be absolute")
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise PublishBlocked(f"publisher {label} is invalid") from error
    if resolved == sandbox_root or not resolved.is_relative_to(sandbox_root):
        raise PublishBlocked(
            f"publisher {label} must be a strict sandbox descendant"
        )
    return resolved


def _formal_capability_dry_run_git(
    actor_root: Path,
    sandbox_root: Path,
    actor_sha: str,
    _repo_root: Path,
    args: list[str],
    _input_text: str | None = None,
    *,
    sandbox_authority: TrustedSandboxDirectoryAuthority | None = None,
) -> str:
    """只在 capability sandbox 模擬 Git I/O，禁止碰正式 repository。"""
    if args == ["rev-parse", "--git-common-dir"]:
        return str(
            _require_sandbox_descendant(
                sandbox_root,
                sandbox_root / ".git",
                "Git root",
            )
        )
    if args in (
        ["fetch", "origin", "main"],
        ["status", "--porcelain"],
        ["worktree", "prune"],
        ["for-each-ref", "--format=%(refname:short)", "refs/tags"],
        ["ls-remote", "--tags", "origin", "refs/tags/v*"],
    ):
        return ""
    if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/main"]):
        return actor_sha
    if args[:3] == ["worktree", "add", "--detach"] and len(args) == 5:
        transaction_root = _require_sandbox_descendant(
            sandbox_root,
            Path(args[3]),
            "transaction root",
        )
        transaction_relative = transaction_root.relative_to(sandbox_root)
        for relative in TRANSACTION_RUNTIME_PATHS:
            source = actor_root / relative
            target_relative = transaction_relative / relative
            if sandbox_authority is None:
                target = transaction_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            else:
                sandbox_authority.copy_file(source, target_relative)
        return ""
    if args[:3] == ["worktree", "remove", "--force"] and len(args) == 4:
        transaction_root = _require_sandbox_descendant(
            sandbox_root,
            Path(args[3]),
            "transaction root",
        )
        if sandbox_authority is None:
            shutil.rmtree(transaction_root, ignore_errors=True)
        else:
            sandbox_authority.remove_tree(transaction_root.relative_to(sandbox_root))
        return ""
    if args and args[0] in {"add", "commit", "tag", "push"}:
        return ""
    raise PublishBlocked(f"unsupported capability dry-run git command: {args}")


def formal_capability_preflight(
    capability: str,
    *,
    run_ids: Iterable[str],
    correlation_id: str,
    trusted_sandbox_root: Path | None = None,
    queue_root: Path | None = None,
    state_root: Path | None = None,
    runtime_receipt: dict[str, Any] | None = None,
    receipt_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """正式 publisher 的公開 bounded validation/transaction/tag/push dry-run 入口。"""
    normalized_receipt_context: dict[str, Any] | None = None
    runtime_identity_digest: str | None = None
    if trusted_sandbox_root is None or queue_root is None or state_root is None:
        raise PublishBlocked("publisher sandbox authority is required")
    if capability not in {"select", "publish", "transaction", "tag", "push"}:
        raise PublishBlocked("publisher capability is invalid")
    sandbox_root = Path(trusted_sandbox_root)
    operation_trace: OperationTraceRecorder | None = None
    try:
        if not correlation_id:
            raise PublishBlocked("publisher capability identity is incomplete")
        if not sandbox_root.is_absolute():
            raise PublishBlocked("publisher sandbox authority must be absolute")
        try:
            resolved_sandbox = sandbox_root.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise PublishBlocked("publisher sandbox authority is invalid") from error
        if resolved_sandbox != sandbox_root or not resolved_sandbox.is_dir():
            raise PublishBlocked("publisher sandbox authority is not canonical")
        sandbox_root = resolved_sandbox
        runtime_identity_digest = _runtime_identity_digest_for_trace(runtime_receipt)
        normalized_receipt_context = _publisher_receipt_context(
            receipt_context,
            sandbox_root=sandbox_root,
        )
        if normalized_receipt_context is not None:
            _validate_publisher_receipt_context_policy(
                normalized_receipt_context,
                capability=capability,
                correlation_id=correlation_id,
                runtime_identity_digest=runtime_identity_digest,
            )
        try:
            selected = sorted(_normalize_exact_run_ids(run_ids) or ())
        except ValueError as error:
            raise PublishBlocked(str(error)) from error
        if not selected:
            raise PublishBlocked("publisher capability identity is incomplete")
        with TrustedSandboxDirectoryAuthority(sandbox_root) as sandbox_authority:
            operation_trace = OperationTraceRecorder(
                anchor_root=sandbox_root,
                anchor_identity=sandbox_authority.identity,
                correlation_id=correlation_id,
                runtime_identity_digest=runtime_identity_digest,
            )
            queue_root = _require_sandbox_descendant(
                sandbox_root,
                Path(queue_root),
                "queue root",
            )
            state_root = _require_sandbox_descendant(
                sandbox_root,
                Path(state_root),
                "publisher state root",
            )
            if (
                queue_root == state_root
                or queue_root.is_relative_to(state_root)
                or state_root.is_relative_to(queue_root)
            ):
                raise PublishBlocked("publisher queue and state roots must not overlap")
            queue_relative = queue_root.relative_to(sandbox_root)
            state_relative = state_root.relative_to(sandbox_root)
            mutation_before = (
                sandbox_authority.exists(queue_relative),
                sandbox_authority.exists(state_relative),
                sandbox_authority.exists(state_relative / "publisher.lock"),
                sandbox_authority.exists(".git"),
            )
            operation_trace.record_path_operation(
                "filesystem-mkdir",
                queue_root,
                lambda: sandbox_authority.makedirs(queue_relative),
            )
            operation_trace.record_path_operation(
                "filesystem-mkdir",
                state_root,
                lambda: sandbox_authority.makedirs(state_relative),
            )
            actor_root = Path(
                os.environ.get(
                    "PANTHEON_RUNTIME_ACTOR_ROOT",
                    Path(__file__).resolve().parents[1],
                )
            ).resolve()
            actor_sha = run_git(actor_root, ["rev-parse", "HEAD"], None)
            if re.fullmatch(r"[0-9a-f]{40}", actor_sha) is None:
                raise PublishBlocked("publisher actor runtime identity is invalid")
            git_trace: list[list[str]] = []

            def dry_run_git(
                repo_root: Path,
                args: list[str],
                input_text: str | None = None,
            ) -> str:
                git_trace.append(list(args))
                operation_name = ""
                operation_target: Path | None = None
                if args[:3] == ["worktree", "add", "--detach"] and len(args) == 5:
                    operation_name = "git-worktree-add"
                    operation_target = Path(args[3])
                elif args[:3] == ["worktree", "remove", "--force"] and len(args) == 4:
                    operation_name = "git-worktree-remove"
                    operation_target = Path(args[3])
                if operation_name and operation_target is not None:
                    return operation_trace.record_path_operation(
                        operation_name,
                        operation_target,
                        lambda: _formal_capability_dry_run_git(
                            actor_root,
                            sandbox_root,
                            actor_sha,
                            repo_root,
                            args,
                            input_text,
                            sandbox_authority=sandbox_authority,
                        ),
                    )
                return _formal_capability_dry_run_git(
                    actor_root,
                    sandbox_root,
                    actor_sha,
                    repo_root,
                    args,
                    input_text,
                    sandbox_authority=sandbox_authority,
                )

            called: list[Callable[..., object]] = [_normalize_exact_run_ids]
            boundary_status = "PASS"
            boundary_result: dict[str, Any] = {}
            if capability == "select":
                boundary_result["validation_mode"] = "exact-run-id"
            elif capability == "publish":
                publish_result = publish_ready_runs(
                    actor_root,
                    queue_root,
                    state_root,
                    dry_run=True,
                    push=False,
                    run_tests=False,
                    release_gate=False,
                    git=dry_run_git,
                    max_runs=1,
                    exact_run_ids=selected,
                    seed_translations=False,
                )
                boundary_status = str(publish_result.get("status") or "")
                if boundary_status not in {"dry-run", "idle"}:
                    raise PublishBlocked(
                        f"publisher dry-run returned unexpected status: {boundary_status or 'missing'}"
                    )
                base_sha = publish_result.get("base_sha")
                if (
                    type(base_sha) is not str
                    or re.fullmatch(r"[0-9a-f]{40}", base_sha) is None
                ):
                    raise PublishBlocked("publisher dry-run runtime identity is missing")
                if boundary_status == "dry-run":
                    ready_runs = publish_result.get("ready_runs")
                    if (
                        not isinstance(ready_runs, list)
                        or not ready_runs
                        or any(run_id not in selected for run_id in ready_runs)
                    ):
                        raise PublishBlocked("publisher dry-run run identity is invalid")
                called.append(publish_ready_runs)
                boundary_result["publisher_result"] = publish_result
            elif capability == "transaction":
                with _isolated_transaction_worktree(
                    actor_root,
                    state_root,
                    dry_run_git,
                    operation_trace=operation_trace,
                    sandbox_authority=sandbox_authority,
                    transaction_name=(
                        "transaction-"
                        + hashlib.sha256(
                            f"{correlation_id}:transaction:{actor_sha}".encode()
                        ).hexdigest()[:24]
                    ),
                ):
                    pass
                called.append(_isolated_transaction_worktree)
                boundary_result["transaction_mode"] = "injected-git-dry-run"
            else:
                capability_version = _version_file_value(actor_root)
                capability_local_tags, capability_remote_tags = _release_tag_snapshot(
                    actor_root, dry_run_git
                )
                capability_namespace_plan = ReleaseNamespacePlan(
                    base_version=capability_version,
                    selected_version=capability_version,
                    selected_tag=f"v{capability_version}",
                    occupied_versions=(),
                    local_tags=capability_local_tags,
                    remote_tags=capability_remote_tags,
                )
                commit_sha = _stage_commit_tag_push(
                    actor_root,
                    capability_version,
                    dry_run_git,
                    namespace_plan=capability_namespace_plan,
                    push=capability == "push",
                    release_gate=False,
                    checked_runner=lambda _repo_root, _args: None,
                )
                if re.fullmatch(r"[0-9a-f]{40}", commit_sha) is None:
                    raise PublishBlocked("publisher release dry-run returned invalid commit sha")
                called.append(_stage_commit_tag_push)
                boundary_result["candidate_sha"] = commit_sha
                boundary_result["release_mode"] = "injected-git-dry-run"

            mutation_after = (
                sandbox_authority.exists(queue_relative),
                sandbox_authority.exists(state_relative),
                sandbox_authority.exists(state_relative / "publisher.lock"),
                sandbox_authority.exists(".git"),
            )
            trace_summary = summarize_operation_trace(operation_trace.events())
            production_mutation = trace_summary["production_mutation"]
            if production_mutation:
                raise PublishBlocked("publisher capability mutation escaped sandbox")
            operation_trace_events = operation_trace.events()
            result = {
                "status": "PASS",
                "boundary_status": boundary_status,
                "capability": capability,
                "run_ids": selected,
                "correlation_id": correlation_id,
                "production_mutation": production_mutation,
                "sandbox_mutation": (
                    mutation_before != mutation_after
                    or trace_summary["sandbox_mutation"]
                ),
                "operation_trace": operation_trace_events,
                "operation_trace_digest": operation_trace.digest(),
                "entrypoint": "scripts.agy_content_publisher:formal_capability_preflight",
                "called_entrypoints": [
                    f"{entrypoint.__module__}:{entrypoint.__name__}"
                    for entrypoint in called
                ],
                "git_trace": git_trace,
                **boundary_result,
            }
            if normalized_receipt_context is not None:
                result["receipt_step"] = _record_positive_receipt_step(
                    sandbox_root=sandbox_root,
                    receipt_context=normalized_receipt_context,
                    capability=capability,
                    correlation_id=correlation_id,
                    runtime_identity_digest=runtime_identity_digest,
                    boundary_result=result,
                )
            return result
    except FilesystemAuthorityError as error:
        blocked = PublishBlocked("publisher sandbox authority identity drift")
        _record_blocked_receipt_evidence_or_fail(
            sandbox_root=sandbox_root,
            receipt_context=normalized_receipt_context,
            capability=capability,
            correlation_id=correlation_id,
            runtime_identity_digest=runtime_identity_digest,
            error=blocked,
        )
        raise blocked from error
    except PublishBlocked as error:
        _record_blocked_receipt_evidence_or_fail(
            sandbox_root=sandbox_root,
            receipt_context=normalized_receipt_context,
            capability=capability,
            correlation_id=correlation_id,
            runtime_identity_digest=runtime_identity_digest,
            error=error,
        )
        raise
    if operation_trace is None:
        raise PublishBlocked("publisher operation trace is unavailable")


class PublishBlocked(ValueError):
    """發布 gate fail-closed。"""


class LocaleQuotaFull(PublishBlocked):
    """正常日量已滿；不是發布故障或重新派工理由。"""


class CapacityStopHold(LocaleQuotaFull):
    """守門員要停線：稿件留在佇列，不領件、不結案；呼叫端須立刻結束本輪，不得改試下一筆。"""



class TransactionLifecycleBusy(PublishBlocked):
    """僅代表交易生命週期的非阻塞取鎖競爭。"""


class PolicyRejected(PublishBlocked):
    """Required policy finding；屬 terminal content state，不是 transport failure。"""

    def __init__(self, findings: list[dict[str, Any]]) -> None:
        self.findings = pipeline.required_policy_findings(findings)
        codes = sorted(
            {str(finding.get("code") or "unknown") for finding in self.findings}
        )
        super().__init__(
            "policy v2 required rejection: " + ",".join(codes or ["unknown"])
        )


class PrerenderTimeout(PublishBlocked):
    """預渲染子程序逾時；保留可重驗的最小診斷。"""

    def __init__(self, diagnostic: dict[str, object]) -> None:
        self.diagnostic = diagnostic
        super().__init__(
            "prerender subprocess timed out: "
            + json.dumps(diagnostic, sort_keys=True)
        )


class PushOutcomeUnknown(PublishBlocked):
    """遠端 atomic push 結果無法安全判定。"""


def _validate_formal_runtime(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
) -> dict[str, Any]:
    actor_root = repo_root.resolve()
    transaction_authority = _TRANSACTION_RUNTIME_AUTHORITY.get()
    if (
        transaction_authority is not None
        and actor_root == transaction_authority[1]
    ):
        _assert_transaction_runtime_matches(*transaction_authority)
        actor_root = transaction_authority[0]
    stopped = _STOPPED_EXACT.get()
    if stopped is not None:
        if (actor_root, queue_root.resolve(), state_root.resolve()) != (stopped.actor, stopped.queue, stopped.state):
            raise PublishBlocked("停止交接的 actor/queue/state 不符")
        history = formal_runtime._validate_stopped_exact(stopped.queue, stopped.state, stopped.receipt, stopped.receipt_sha256)
        if run_git(actor_root, ["rev-parse", "HEAD"], None) != stopped.head:
            raise PublishBlocked("停止交接的執行版本已改變")
        return {"historical_runtime": history, "status": "STOPPED_EXACT", "execution_actor": str(stopped.actor),
                "execution_sha": stopped.head, "execution_digest": stopped.digest, "exact_run_id": stopped.run_id}
    return formal_runtime.validate_runtime_tick(
        "com.pantheon.agy-content-publisher",
        queue_root=queue_root.resolve(),
        state_root=state_root.resolve(),
        actor_root=actor_root,
        log_root=Path(os.environ.get("PANTHEON_RUNTIME_LOG_ROOT", Path.cwd())),
    )


def runtime_manifest(repo_root: Path) -> dict[str, Any]:
    """以封閉 path set 建立 Publisher runtime bytes manifest。"""
    paths = sorted(TRANSACTION_RUNTIME_PATHS)
    if not paths or len(paths) != len(set(paths)):
        raise PublishBlocked("publisher runtime manifest paths are invalid")
    files: list[dict[str, Any]] = []
    for relative in paths:
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise PublishBlocked("publisher runtime manifest path is invalid")
        path = repo_root / relative_path
        if not path.is_file():
            raise PublishBlocked(
                f"publisher runtime manifest path is missing: {relative}"
            )
        body = path.read_bytes()
        files.append(
            {
                "path": relative,
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    return {
        "schema_version": RUNTIME_MANIFEST_SCHEMA_VERSION,
        "files": files,
    }


def _runtime_manifest_digest(manifest: dict[str, Any]) -> str:
    encoded = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def runtime_manifest_digest(repo_root: Path) -> str:
    return _runtime_manifest_digest(runtime_manifest(repo_root))


class MutationJournal:
    """記錄 publisher write-set 的 pre/post image，避免 recovery 覆寫並行 bytes。"""

    def __init__(self, repo_root: Path, git: GitRunner) -> None:
        self.repo_root = repo_root
        self.git = git
        self.pre_images: dict[str, bytes | None] = {}
        self.expected_post_images: dict[str, bytes | None] = {}
        self.unattributed_paths: set[str] = set()
        self.selected_run_ids: list[str] = []
        self.selected_inputs: list[tuple] = []
        self.input_revalidations: dict[str, Callable[[], None]] = {}
        self.article_apply_guard: Callable[[], None] | None = None
        self.mutation_started = False
        self.created_tags: dict[str, str] = {}
        self._locks: ExitStack | None = None
        self._lock_paths: tuple[tuple[Path, Path | None], list[Path]] | None = None
        self._scope_active = False
        self._writer_held = False
        self._state_root: Path | None = None
        self.isolated = False
        self.prepared_approvals: dict[Path, Path] = {}
        self.deferred: list[tuple[str, str]] = []
        self.commit_sha: str | None = None
        self.prepush_control_write_failed = False

    @contextmanager
    def state_scope(
        self, state_root: Path | None, *, blocking: bool | float | None = None
    ) -> Iterator[bool]:
        """同一輪 wrapper/lane 共用實際 fd；scope 結束才釋放 final writer。

        blocking=None（預設）為有界等待，等不到才回 False；浮點數為自訂等待秒數；True 為無限等待，
        False 維持立即放棄，供必須立刻讓路的准入檢查沿用。
        """
        if self._scope_active:
            if state_root != self._state_root:
                raise PublishBlocked("publisher state scope differs")
            yield True
            return
        self._state_root = state_root
        self._scope_active = True
        try:
            try:
                self._acquire_state(blocking=blocking)
            except BlockingIOError:
                yield False
                return
            authority = _TRANSACTION_RUNTIME_AUTHORITY.get()
            self.isolated = bool(
                authority is not None
                and self.repo_root.resolve() == authority[1]
                and authority[0] != authority[1]
                and _repo_lock_path(self.repo_root, self.git).resolve()
                == _repo_lock_path(authority[0], self.git).resolve()
            )
            yield True
        finally:
            try:
                self._release_locks()
            finally:
                self._scope_active = False

    def _resolve_lock_paths(self) -> list[Path]:
        """解析一次鎖檔路徑並快取；輪詢重試不重跑 git rev-parse。"""
        key = (self.repo_root, self._state_root)
        cached = self._lock_paths
        if cached is not None and cached[0] == key:
            return cached[1]
        paths = [_repo_lock_path(self.repo_root, self.git)]
        if self._state_root is not None:
            self._state_root.mkdir(parents=True, exist_ok=True)
            paths.append(self._state_root / "publisher.lock")
        self._lock_paths = (key, paths)
        return paths

    def _acquire_state(self, *, blocking: bool | float | None) -> None:
        if self._locks is not None:
            return
        if blocking is None or type(blocking) is float:
            started = time.monotonic()
            deadline = started + max(0.0, min(
                STATE_LOCK_WAIT_SECONDS if blocking is None else blocking, _state_lock_wait_remaining(),
            ))
            # 等待期間仍持有 runtime-work.lock 的 SH，會延後守門員停線／回滾的
            # LOCK_EX（逾時 30 秒）。因此每輪輪詢都重查待停機旗標，一旦 Guard
            # 已持久化停機意圖就立刻放棄等待，讓 RuntimeWorkBusy 上拋至
            # EX_TEMPFAIL 退出並釋放 SH；等待上限亦收斂到遠小於該逾時。
            yield_check = _capacity_stop_check()
            self._resolve_lock_paths()
            try:
                while True:
                    yield_check()
                    try:
                        self._acquire_state(blocking=False)
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        time.sleep(min(STATE_LOCK_WAIT_POLL_SECONDS, remaining))
                        continue
                    yield_check()
                    return
            finally:
                _state_lock_wait_spend(time.monotonic() - started)
        from scripts import pantheon_content_release_preservation as preservation
        locks = ExitStack()
        try:
            paths = self._resolve_lock_paths()
            for path in paths:
                stream = locks.enter_context(path.open("a+"))
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            native = formal_runtime._WORK_LEASE.get()
            if (self._state_root is not None and native is not None
                    and formal_runtime._WORK_LEASE_ROOT.get() == self._state_root):
                formal_runtime._verify_work_lease(native, self._state_root / "runtime-work.lock")
                # 原生 SH 的獨立 fd 覆蓋整段 publisher 鎖；不信 inherited-only fd。
                locks.enter_context(formal_runtime._shared_runtime_lock(self._state_root))
                authority = _TRANSACTION_RUNTIME_AUTHORITY.get()
                repos = (self.repo_root, authority[0]) if authority and authority[1] == self.repo_root else (self.repo_root,)
                # LIFO：先複驗原件，再關閉 SH 與既有兩把鎖。
                locks.enter_context(preservation.historical_proof_scope(self, locks, repos))
        except BaseException:
            locks.close()
            raise
        self._locks = locks

    def _release_locks(self) -> None:
        original_error = sys.exception()
        try:
            if self._locks is not None:
                self._locks.close()
        except BaseException as error:
            if original_error is not None:
                raise error from original_error
            raise
        finally:
            self._locks = None
            self._writer_held = False

    def prepare(self) -> None:
        if self.isolated:
            self._release_locks()

    def acquire_writer(self) -> None:
        """固定 common→state→lifecycle；先取得的 state fd 不重入 flock。"""
        self._acquire_state(blocking=True)
        if not self._writer_held:
            self._locks.enter_context(_transaction_lifecycle_lock(self.repo_root, self.git, blocking=True))
            self._writer_held = True

    def write_approval(self, path: Path, payload: dict[str, Any]) -> None:
        if self.isolated and not self._writer_held:
            private = self.repo_root.parent / "prepare" / path.parent.name / "approval.json"
            _write_json(private, payload)
            self.prepared_approvals[path] = private
        else:
            _write_json(path, payload)

    def flush_approvals(self) -> None:
        for target, private in self.prepared_approvals.items():
            _write_json(target, _read_json(private))
        self.prepared_approvals.clear()

    def flush_deferred(self) -> None:
        if self.deferred:
            self.acquire_writer()
            eligible = set(self.recovery_run_ids(self._state_root, "translation"))
            for run_id, reason in self.deferred:
                if run_id in eligible:
                    _record_translation_deferred(self._state_root, run_id, reason)
            self.deferred.clear()

    def _owned_files(self) -> set[str]:
        paths = set(_git_paths(self.repo_root, self.git, ["ls-files", "-co", "--exclude-standard", "-z"]))
        return {path for path in paths if _publisher_owned_path(path)}

    def _read(self, relative: str) -> bytes | None:
        path = self.repo_root / relative
        return path.read_bytes() if path.is_file() else None

    def begin(self) -> None:
        if self.mutation_started:
            return
        self.pre_images = {relative: self._read(relative) for relative in self._owned_files()}
        self.expected_post_images = dict(self.pre_images)
        self.mutation_started = True

    def checkpoint(self, post_images: dict[str, bytes | None] | list[str] | None = None) -> None:
        if not self.mutation_started:
            return
        if not isinstance(post_images, dict):
            paths = post_images or sorted(self._owned_files())
            for relative in paths:
                if _publisher_owned_path(relative):
                    self.pre_images.setdefault(relative, None)
                    self.unattributed_paths.add(relative)
            return
        for relative, post_image in post_images.items():
            if _publisher_owned_path(relative):
                self.pre_images.setdefault(relative, None)
                self.expected_post_images[relative] = post_image
                self.unattributed_paths.discard(relative)

    def capture_article_apply(self, mutation: Callable[[], Any]) -> Any:
        """每次實際 article apply 都消耗一次；失敗也不退還本次呼叫額度。"""
        if self.article_apply_guard is not None:
            self.article_apply_guard()
        return self.capture(mutation)

    def capture(self, mutation: Callable[[], Any]) -> Any:
        """在單一 publisher helper 邊界內捕捉可歸因的 before/after image。"""
        if not self.mutation_started:
            return mutation()
        before_paths = self._owned_files() | set(self.pre_images)
        before = {relative: self._read(relative) for relative in before_paths}
        try:
            return mutation()
        finally:
            after_paths = self._owned_files() | set(before)
            after = {relative: self._read(relative) for relative in after_paths}
            self.checkpoint(
                {
                    relative: after.get(relative)
                    for relative in before_paths | after_paths
                    if before.get(relative) != after.get(relative)
                }
            )

    def select_runs(self, run_ids: list[str]) -> None:
        self.selected_run_ids = list(run_ids)

    def recovery_run_ids(self, state_root: Path, phase: str) -> list[str]:
        """回復只寫仍屬本輪的候選；保留 prepare 期間他輪新增的終態。"""
        if not self.selected_inputs:
            return self.selected_run_ids
        eligible = []
        for item in self.selected_inputs:
            try:
                _revalidate_selected_run_state(state_root, [item], phase, check_unresolved=False)
                self.input_revalidations[str(item[0]["run_id"])]()
            except (PublishBlocked, OSError, ValueError, KeyError):
                continue
            eligible.append(str(item[0]["run_id"]))
        return eligible

    def image_metadata(self) -> dict[str, dict[str, str | bool | None]]:
        relatives = sorted(set(self.pre_images) | set(self.expected_post_images))
        return {
            relative: {
                "pre_exists": self.pre_images.get(relative) is not None,
                "pre_sha256": _bytes_sha256(self.pre_images.get(relative)),
                "expected_post_exists": self.expected_post_images.get(relative) is not None,
                "expected_post_sha256": _bytes_sha256(self.expected_post_images.get(relative)),
                "attributed": relative not in self.unattributed_paths,
            }
            for relative in sorted(set(relatives) | self.unattributed_paths)
        }


@contextmanager
def _publisher_writer_scope(
    repo_root: Path, state_root: Path | None, git: GitRunner,
    journal: MutationJournal | None = None,
) -> Iterator[None]:
    owner = journal or MutationJournal(repo_root, git)
    with owner.state_scope(state_root, blocking=True):
        owner.acquire_writer()
        yield


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _trim_log_file(
    path: Path,
    *,
    max_bytes: int = PUBLISHER_LOG_MAX_BYTES,
    retain_bytes: int = PUBLISHER_LOG_RETAIN_BYTES,
) -> bool:
    """同 inode 保留 log 尾端，避免破壞 launchd 已開啟的輸出描述符。"""
    if max_bytes <= 0 or retain_bytes <= 0 or retain_bytes >= max_bytes:
        raise ValueError("log limits must satisfy 0 < retain_bytes < max_bytes")
    try:
        with path.open("r+b") as log:
            log.seek(0, os.SEEK_END)
            size = log.tell()
            if size <= max_bytes:
                return False
            log.seek(-min(size, retain_bytes), os.SEEK_END)
            tail = log.read()
            log.seek(0)
            log.write(tail)
            log.truncate()
    except FileNotFoundError:
        return False
    return True


def _trim_configured_launchd_logs() -> None:
    for variable in (
        "PANTHEON_PUBLISHER_STDOUT_LOG",
        "PANTHEON_PUBLISHER_STDERR_LOG",
    ):
        configured = os.environ.get(variable)
        if configured:
            _trim_log_file(Path(configured).expanduser())


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: object) -> None:
    pipeline.write_json(path, payload)


def _bytes_sha256(value: bytes | None) -> str | None:
    return hashlib.sha256(value).hexdigest() if value is not None else None


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _repo_lock_path(
    repo_root: Path,
    git: GitRunner,
    operation_trace: OperationTraceRecorder | None = None,
    sandbox_authority: TrustedSandboxDirectoryAuthority | None = None,
) -> Path:
    try:
        common_dir = Path(git(repo_root, ["rev-parse", "--git-common-dir"], None))
        if not common_dir.is_absolute():
            common_dir = repo_root / common_dir
    except (OSError, subprocess.CalledProcessError):
        common_dir = repo_root / ".git"
    if operation_trace is None:
        common_dir.mkdir(parents=True, exist_ok=True)
    elif sandbox_authority is not None:
        try:
            relative_common_dir = common_dir.relative_to(sandbox_authority.root)
        except ValueError as error:
            raise FilesystemAuthorityError(
                "sandbox relative target escaped sandbox"
            ) from error
        operation_trace.record_path_operation(
            "filesystem-git-common-dir-mkdir",
            common_dir,
            lambda: sandbox_authority.makedirs(relative_common_dir),
        )
    else:
        operation_trace.record_path_operation(
            "filesystem-git-common-dir-mkdir",
            common_dir,
            lambda: common_dir.mkdir(parents=True, exist_ok=True),
        )
    return common_dir / "agy-content-publisher.transaction.lock"


def _retry_path(state_root: Path, phase: str, run_id: str) -> Path:
    safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "-", run_id).strip("-") or "unknown"
    return state_root / "retry" / phase / f"{safe_run_id}.json"


def _policy_rejection_path(state_root: Path, phase: str, run_id: str) -> Path:
    safe_run_id = re.sub(r"[^0-9A-Za-z._-]+", "-", run_id).strip("-") or "unknown"
    return state_root / "policy-rejections" / phase / f"{safe_run_id}.json"


def _record_policy_rejection(
    state_root: Path,
    phase: str,
    state: dict[str, Any],
    candidate: dict[str, Any],
    findings: list[dict[str, Any]],
) -> Path:
    """Policy rejection 是 terminal content state，不建立 transport retry。"""
    run_id = str(state.get("run_id") or candidate.get("run_id") or "unknown")
    article_ids = [
        str(article.get("id") or article.get("article_id") or "")
        for article in candidate.get("articles") or []
        if isinstance(article, dict)
    ]
    required = pipeline.required_policy_findings(findings)
    input_hash = hashlib.sha256(pipeline.compact_json_bytes(candidate)).hexdigest()
    path = _policy_rejection_path(state_root, phase, run_id)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "status": "POLICY_REJECTED",
        "terminal": True,
        "retry_eligible": False,
        "policy_version": pipeline.publication_policy_version(),
        "validator_result": "FAIL",
        "run_id": run_id,
        "article_ids": article_ids,
        "failure_codes": sorted({str(item.get("code") or "unknown") for item in required}),
        "findings": required,
        "input_hash": input_hash,
        "recorded_at": _now(),
    }
    if path.is_file():
        existing = _read_json(path)
        if existing.get("input_hash") == input_hash:
            return path
    _atomic_write_json(path, payload)
    _record_quarantine(
        state_root,
        state,
        f"policy_v2_required:{','.join(payload['failure_codes'])}",
    )
    return path


def _record_runtime_policy_rejections(
    queue_root: Path,
    state_root: Path,
    phase: str,
    run_ids: list[str],
    error: PolicyRejected,
) -> list[Path]:
    """把 mutation 後的 prerender policy failure 綁回 candidate run。"""
    states: dict[str, dict[str, Any]] = {}
    for state_path in _run_files(queue_root):
        try:
            state = _read_json(state_path)
        except (OSError, json.JSONDecodeError):
            continue
        run_id = str(state.get("run_id") or "")
        if run_id in run_ids:
            states[run_id] = state
    recorded: list[Path] = []
    for run_id in run_ids:
        state = states.get(run_id)
        if state is None:
            raise PublishBlocked(
                f"policy rejection state missing for runtime run: {run_id}"
            ) from error
        run_dir = Path(str(state.get("run_dir") or ""))
        result = state.get("result") if isinstance(state.get("result"), dict) else {}
        candidate_path = Path(
            str(result.get("candidate") or run_dir / "candidate.json")
        )
        candidate = _read_json(candidate_path)
        article_ids = {
            str(article.get("id") or article.get("article_id") or "")
            for article in candidate.get("articles") or []
            if isinstance(article, dict)
        }
        findings = [
            finding
            for finding in error.findings
            if str(finding.get("article_id") or "") in article_ids
        ]
        if not findings:
            continue
        recorded.append(
            _record_policy_rejection(
                state_root,
                phase,
                state,
                candidate,
                findings,
            )
        )
    if not recorded:
        raise PublishBlocked(
            "runtime policy rejection did not match any selected candidate"
        ) from error
    return recorded


def _unresolved_push_path(state_root: Path) -> Path:
    return state_root / "push-outcome-unresolved.json"


def _assert_no_unresolved_push(state_root: Path) -> None:
    path = _unresolved_push_path(state_root)
    if path.is_file():
        raise PublishBlocked(f"unresolved push control record blocks publisher mutation: {path}")


def _publication_records(
    phase: str, candidates: list[dict[str, Any]], *, version: str,
    commit_sha: str, base_sha: str, changed: list[str], article_count: int,
    published_at: str, pushed: bool, policy_version: str | None = None,
    create_inputs: dict[str, dict[str, Any]] | None = None,
    independent_run_ids: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """正常發布與補帳共用的 canonical 身份欄位；翻譯交接另外記錄。"""
    id_key = "id" if phase == "create" else "article_id"
    entries = [
        {"run_id": candidate["run_id"], "version": version, "commit_sha": commit_sha,
         "published_at": published_at,
         "article_ids": [str(article[id_key]) for article in candidate["articles"]],
         "translation_seed_status": "pending"}
        for candidate in candidates
    ]
    article_ids = [article_id for entry in entries for article_id in entry["article_ids"]]
    evidence = {
        "schema_version": SCHEMA_VERSION,
        "status": "PUBLISHED" if phase == "create" else "PUBLISHED_REWRITE",
        "base_sha": base_sha, "commit_sha": commit_sha, "version": version,
        "run_ids": [entry["run_id"] for entry in entries],
        "article_ids": sorted(article_ids) if phase == "create" else article_ids,
        "changed": sorted(set(changed)), "public_article_count": article_count,
        "seeded_translation_runs": [], "pushed": pushed,
        "policy_version": policy_version if policy_version is not None else pipeline.publication_policy_version(),
        "validator_result": "PASS", "failure_codes": [],
        "input_hash": hashlib.sha256(pipeline.compact_json_bytes(candidates)).hexdigest(),
    }
    if create_inputs:
        evidence["create_inputs"] = json.loads(pipeline.compact_json_bytes(create_inputs))
        for entry in entries:
            if entry["run_id"] in create_inputs:
                entry["create_input"] = json.loads(pipeline.compact_json_bytes(create_inputs[entry["run_id"]]))
                if entry["create_input"]["source"]["locale"] in NATIVE_LOCALES:
                    entry["translation_seed_status"] = "seeded"
                    entry["translation_run_ids"] = []
    independent = set(independent_run_ids)
    if independent:
        if not independent <= {e["run_id"] for e in entries}:
            raise PublishBlocked("independent publication run identity differs")
        evidence["independent_run_ids"] = sorted(independent)
        for entry in entries:
            if entry["run_id"] in independent:
                entry["publication_mode"] = "independent_locales"
                entry["translation_seed_status"] = "not_required"
                entry["translation_seed_policy"] = "independent_locales"
                entry["translation_run_ids"] = []
    return entries, evidence


@contextmanager
def _committed_article_view(repo_root: Path, sha: str, git: GitRunner) -> Iterator[Path]:
    """只在暫存目錄展開 committed article 讀取所需檔案，不切換工作區。"""
    with tempfile.TemporaryDirectory(prefix="publisher-reconcile-") as directory:
        root = Path(directory)
        for name in git(repo_root, ["ls-tree", "-r", "--name-only", sha], None).splitlines():
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise PublishBlocked("committed article path is invalid")
            if name != "package.json" and not (name.startswith("app/") and relative.suffix in {".js", ".json"}):
                continue
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(git(repo_root, ["show", "--format=", f"{sha}:{name}"], None), encoding="utf-8")
        yield root


def _reconciliation_records(
    repo_root: Path, state_root: Path, queue_root: Path | None,
    control: dict[str, Any], git: GitRunner,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """舊 control 由 queue、hash-bound review、parent source 與 committed release 交叉證明。"""
    phase, sha, version, run_ids = (control[key] for key in ("phase", "candidate_sha", "version", "run_ids"))
    if control.get("publication_mode") not in {None, "independent_locales"}:
        raise PublishBlocked("reconciliation publication mode is invalid")
    if queue_root is None or phase not in {"create", "rewrite"}:
        raise PublishBlocked("reconciliation source unavailable: complete create/rewrite queue artifacts required")
    states: dict[str, Path] = {}
    for path in _run_files(queue_root):
        run_id = _read_json(path).get("run_id")
        if run_id in run_ids:
            if run_id in states:
                raise PublishBlocked("reconciliation queue run identity is ambiguous")
            states[run_id] = path
    candidates = []
    create_inputs: dict[str, dict[str, Any]] = {}
    for run_id in run_ids:
        if run_id not in states:
            raise PublishBlocked("reconciliation source unavailable: queue run missing")
        state, candidate, review = _load_completed_run(states[run_id])
        if phase == "create":
            binding = _validated_create_publication_input(repo_root, state, candidate)
            if binding is not None:
                create_inputs[run_id] = binding
        if candidate.get("mode") != {"create": "create", "rewrite": "rewrite_existing_body"}[phase] or not _review_is_clean_approve(review):
            raise PublishBlocked("reconciliation candidate mode or review differs")
        candidates.append(candidate)
    parents = git(repo_root, ["rev-list", "--parents", "-n", "1", sha], None).split()
    if len(parents) != 2 or parents[0] != sha or not re.fullmatch(r"[0-9a-f]{40}", parents[1]):
        raise PublishBlocked("reconciliation requires the exact single-parent release commit")
    base_sha = parents[1]
    def committed(name: str) -> str:
        return git(repo_root, ["show", "--format=", f"{sha}:{name}"], None)
    if json.loads(committed("package.json")).get("version") != version or not re.search(r'^version = "' + re.escape(version) + r'"$', committed("pyproject.toml"), re.MULTILINE):
        raise PublishBlocked("reconciliation committed version differs")
    changelog = committed("CHANGELOG.md")
    sections = re.split(r"(?m)^## ", changelog)[1:]
    if not sections or not sections[0].startswith(f"[{version}] - "):
        raise PublishBlocked("reconciliation release changelog differs")
    section = sections[0]
    declared_runs = re.findall(r"run_id：([^。\n]+)。", section)
    if declared_runs != [", ".join(run_ids)] or f"`v{version}`" not in section:
        raise PublishBlocked("reconciliation committed run identities differ")
    evidence_dir = Path(control["publish_evidence"]).parent
    evidence_rel = evidence_dir.relative_to(repo_root).as_posix() if evidence_dir.is_relative_to(repo_root) else str(evidence_dir)
    if f"- 證據：`{evidence_rel}`" not in section:
        raise PublishBlocked("reconciliation committed evidence path differs")
    changed = git(repo_root, ["diff", "--name-only", base_sha, sha, "--"], None).splitlines()
    if phase == "rewrite":
        with _committed_article_view(repo_root, base_sha, git) as base:
            inventory = _assert_rewrite_source_matches(base, candidates)
        modules = [name for name in changed if re.fullmatch(r"app/web/static/article-rewrite-[a-z0-9-]+\.js", name)]
        if len(modules) != 1:
            raise PublishBlocked("reconciliation rewrite release module is ambiguous")
        release_id = Path(modules[0]).name.removeprefix("article-rewrite-").removesuffix(".js")
        if committed(modules[0]).strip() != _rewrite_release_module(release_id, candidates, inventory).strip():
            raise PublishBlocked("reconciliation committed candidate payload differs")
    else:
        for candidate in candidates:
            slug, identifier = pipeline._safe_identifier(candidate["run_id"])
            native = candidate["articles"][0].get("locale") in NATIVE_LOCALES
            if native:
                name = f"app/web/static/article-locale-{slug}.js"
                records = [{**article, "runId": candidate["run_id"], "articleId": article["id"],
                            "origin": "native", "canonicalPath": pipeline._article_route(article)}
                           for article in candidate["articles"]]
                expected = multilingual._locale_module_text(candidate["run_id"], records)
            else:
                name = f"app/web/static/article-expansion-agy-{slug}.js"
                records = [{key: value for key, value in article.items() if key != "bodySections"} for article in candidate["articles"]]
                bodies = {str(article["slug"]): article["bodySections"] for article in candidate["articles"]}
                expected = (
                    "// AGY 核准文章批次；由 scripts/agy_seo_copy_pipeline.py 產生。\n\n"
                    f"export const AGY_{identifier}_ARTICLE_RECORDS = {json.dumps(records, ensure_ascii=False, indent=2)};\n\n"
                    f"export const AGY_{identifier}_ARTICLE_BODY_LIBRARY = {json.dumps(bodies, ensure_ascii=False, indent=2)};\n"
                )
            if name not in changed or committed(name).strip() != expected.strip():
                raise PublishBlocked("reconciliation committed candidate payload differs")
    with _committed_article_view(repo_root, sha, git) as released:
        inventory = pipeline._existing_rewrite_inventory(released)
        native_inventory = {(row["locale"], row["articleId"]): {
            "record": row, "currentBody": row["bodySections"], "canonicalPath": row["canonicalPath"],
        } for row in multilingual._locale_inventory(released) if row.get("origin") == "native"}
    article_ids = []
    identities = set()
    for candidate in candidates:
        for article in candidate["articles"]:
            article_id = article["id" if phase == "create" else "article_id"]
            identity = (str(article.get("locale") or "zh-TW"), article_id)
            current = native_inventory.get(identity) if identity[0] != "zh-TW" else inventory.get(article_id)
            if identity in identities or current is None or current["currentBody"] != article["bodySections"] or current["record"].get("publicationPolicy") != article["publicationPolicy"]:
                raise PublishBlocked("reconciliation active release candidate differs")
            if phase == "create":
                record = current["record"]
                # registry 會擴充 tags；其餘 candidate 原始欄位仍須逐項相符。
                original_tags = record.get("originalTags", record.get("tags"))
                active_tags = record.get("tags")
                if (any(record.get(key) != value for key, value in article.items()
                        if key not in {"bodySections", "tags"})
                    or original_tags != article["tags"]
                    or not isinstance(active_tags, list)
                    or any(tag not in active_tags for tag in article["tags"])
                    or current.get("canonicalPath") != pipeline._article_route(article)):
                    raise PublishBlocked("reconciliation active create identity or canonical path differs")
            if phase == "rewrite" and _rewrite_identity_for_inventory_item(current) != article["identity"]:
                raise PublishBlocked("reconciliation active release identity differs")
            article_ids.append(article_id)
            identities.add(identity)
    count = re.findall(r"公開文章總數：(\d+)", section)
    if count != [str(len(inventory))]:
        raise PublishBlocked("reconciliation committed article count differs")
    policies = {article["publicationPolicy"]["policyVersion"] for candidate in candidates for article in candidate["articles"]}
    if len(policies) != 1:
        raise PublishBlocked("reconciliation candidate policy versions differ")
    entries, evidence = _publication_records(
        phase, candidates, version=version, commit_sha=sha, base_sha=base_sha,
        changed=changed, article_count=len(inventory), pushed=True,
        published_at=git(repo_root, ["show", "-s", "--format=%cI", sha], None),
        policy_version=policies.pop(), create_inputs=create_inputs,
        **({"independent_run_ids": run_ids} if control.get("publication_mode") == "independent_locales" else {}),
    )
    # 舊版本沒有保存歷史 backlog／seed 結果；不以現在的 queue 偽造當時狀態。
    evidence["reconciliation_source"] = "committed_release_and_retained_queue"
    if phase == "rewrite":
        evidence["legacy_cutoff_count"] = LEGACY_ARTICLE_COUNT_CUTOFF
    return entries, evidence


def _reconcile_unresolved_push(
    repo_root: Path, state_root: Path, git: GitRunner, *, queue_root: Path | None = None,
) -> dict[str, Any]:
    """共用 publisher 鎖，先驗明遠端與來源，再補 canonical 帳證並回讀。"""
    journal = MutationJournal(repo_root, git)
    with journal.state_scope(state_root) as admitted:
        if not admitted:
            raise PublishBlocked("reconciliation publisher lock is busy")
        journal.acquire_writer()
        try:
            return _reconcile_unresolved_push_locked(repo_root, state_root, git, queue_root=queue_root)
        except PublishBlocked:
            raise
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            raise PublishBlocked(f"reconciliation source unavailable or invalid: {type(error).__name__}") from error


def _reconcile_unresolved_push_locked(
    repo_root: Path, state_root: Path, git: GitRunner, *, queue_root: Path | None,
) -> dict[str, Any]:
    path = _unresolved_push_path(state_root)
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "status": "idle"}
    control = _read_json(path)
    candidate_sha, version, phase, run_ids = (control.get(key) for key in ("candidate_sha", "version", "phase", "run_ids"))
    if (control.get("schema_version") != SCHEMA_VERSION
        or not isinstance(candidate_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", candidate_sha)
        or not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
        or phase not in {"create", "rewrite", "translation"}
        or not isinstance(run_ids, list) or not run_ids
        or any(not isinstance(value, str) or not value for value in run_ids)
        or len(set(run_ids)) != len(run_ids)):
        raise PublishBlocked("unresolved push control record is invalid")
    label = {"create": "publish", "rewrite": "rewrite", "translation": "translation"}[phase]
    evidence_path = state_root / "evidence" / f"{label}-{version}" / f"{label}-evidence.json"
    if Path(str(control.get("publish_evidence") or "")).resolve() != evidence_path.resolve():
        raise PublishBlocked("reconciliation canonical evidence path differs")
    git(repo_root, ["fetch", "origin", "main"], None)
    remote_main = git(repo_root, ["rev-parse", "origin/main"], None)
    remote_tags = git(
        repo_root,
        ["ls-remote", "origin", f"refs/tags/v{version}", f"refs/tags/v{version}^{{}}"],
        None,
    )
    reconcile_ref = f"refs/agy-publisher-reconcile/v{version}"
    remote_tag = ""
    if remote_tags.strip():
        try:
            git(repo_root, ["fetch", "--force", "origin", f"refs/tags/v{version}:{reconcile_ref}"], None)
            remote_tag = git(repo_root, ["rev-parse", f"{reconcile_ref}^{{}}"], None)
        finally:
            git(repo_root, ["update-ref", "-d", reconcile_ref], None)
    if remote_main != candidate_sha or remote_tag != candidate_sha:
        raise PublishBlocked("unresolved push remote refs have not converged")


    if phase == "translation":
        # 保留舊 translation 的完整帳證收斂路徑；缺帳仍交既有 prepared seam。
        ledger = _load_ledger(state_root)
        converged_runs = {
            str(item.get("run_id")) for item in ledger["translation_published_runs"]
            if item.get("version") == version and item.get("commit_sha") == candidate_sha
        }
        if not set(run_ids).issubset(converged_runs) or not evidence_path.is_file():
            raise PublishBlocked("translation reconciliation requires existing converged ledger and evidence; use prepared seam for recovery")
        evidence = _read_json(evidence_path)
        if (evidence.get("status") != "PUBLISHED_TRANSLATION"
            or evidence.get("commit_sha") != candidate_sha or evidence.get("version") != version
            or not set(run_ids).issubset(set(evidence.get("run_ids", [])))):
            raise PublishBlocked("unresolved push translation publish evidence has not converged")
        if _load_ledger(state_root) != ledger or _read_json(evidence_path) != evidence or _read_json(path) != control:
            raise PublishBlocked("translation reconciliation account/control readback differs")
        path.unlink()
        return {"schema_version": SCHEMA_VERSION, "status": "PUSH_OUTCOME_RECONCILED",
                "candidate_sha": candidate_sha, "version": version, "phase": phase, "run_ids": run_ids}

    entries, expected = _reconciliation_records(repo_root, state_root, queue_root, control, git)
    ledger_key = {"create": "published_runs", "rewrite": "rewrite_released_runs"}[phase]
    ledger = _load_ledger(state_root)
    # run 與 release 的 owner 跨 phase／lifecycle 唯一；歷史文章可由不同 run 合法重寫。
    for bucket in ("published_runs", "rewrite_released_runs", "translation_published_runs",
                   "superseded_runs", "quarantined_runs", "translation_deferred_runs"):
        items = ledger[bucket]
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise PublishBlocked("reconciliation ledger ownership records are invalid")
        for item in items:
            owns_run = item.get("run_id") in run_ids
            owns_release = item.get("version") == version or item.get("commit_sha") == candidate_sha
            if (bucket != ledger_key and (owns_run or owns_release)) or (owns_release and not owns_run):
                raise PublishBlocked("reconciliation ledger phase/lifecycle ownership conflicts")
    missing = []
    for entry in entries:
        matches = [item for item in ledger[ledger_key] if item.get("run_id") == entry["run_id"]]
        if len(matches) > 1 or (matches and any(matches[0].get(key) != entry[key] for key in ("run_id", "version", "commit_sha", "article_ids"))):
            raise PublishBlocked("reconciliation existing ledger identity differs")
        if matches and matches[0].get("create_input") != entry.get("create_input"):
            raise PublishBlocked("reconciliation existing ledger create input differs")
        if matches and (not matches[0].get("published_at") or matches[0].get("translation_seed_status") not in {"pending", "seeded", "not_required"}):
            raise PublishBlocked("reconciliation existing ledger contract is incomplete")
        if matches and matches[0].get("publication_mode") != entry.get("publication_mode"):
            raise PublishBlocked("reconciliation existing publication mode differs")
        if matches and entry.get("publication_mode") == "independent_locales" and any(
            matches[0].get(key) != entry[key] for key in ("translation_seed_status", "translation_seed_policy")
        ):
            raise PublishBlocked("reconciliation existing independent translation contract differs")
        if matches and matches[0].get("translation_seed_status") == "not_required" and matches[0].get("translation_seed_policy") != "independent_locales":
            raise PublishBlocked("reconciliation translation waiver is not explicit")
        if not matches:
            missing.append(entry)
    evidence_exists = evidence_path.exists()
    evidence = _read_json(evidence_path) if evidence_exists else None
    if evidence_exists and not isinstance(evidence, dict):
        raise PublishBlocked("reconciliation existing publish evidence must be an object")
    identity_keys = ("schema_version", "status", "base_sha", "commit_sha", "version", "run_ids", "article_ids", "public_article_count", "pushed", "policy_version", "validator_result", "failure_codes", "input_hash")
    if evidence is not None and evidence.get("independent_run_ids") != expected.get("independent_run_ids"):
        raise PublishBlocked("reconciliation existing publication mode evidence differs")
    if evidence is not None and evidence.get("create_inputs") != expected.get("create_inputs"):
        raise PublishBlocked("reconciliation existing evidence create input differs")
    if evidence is not None and any(evidence.get(key) != expected[key] for key in identity_keys):
        raise PublishBlocked("reconciliation existing publish evidence identity differs")
    if evidence is not None and (not isinstance(evidence.get("changed"), list) or any(not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts for name in evidence["changed"]) or not isinstance(evidence.get("seeded_translation_runs"), list)):
        raise PublishBlocked("reconciliation existing publish evidence contract is incomplete")
    # 所有衝突都在第一筆寫入之前拒絕；中途停止只留下可再次核對的 canonical 檔。
    if missing:
        ledger[ledger_key].extend(missing)
        _atomic_write_json(_ledger_path(state_root), ledger)
    if _load_ledger(state_root) != ledger:
        raise PublishBlocked("reconciliation ledger readback differs")
    if evidence is None:
        expected.update(_translation_seed_evidence(state_root))
        _atomic_write_json(evidence_path, expected)
        evidence = expected
    if _load_ledger(state_root) != ledger or _read_json(evidence_path) != evidence or _read_json(path) != control:
        raise PublishBlocked("reconciliation evidence/control readback differs")
    path.unlink()
    return {"schema_version": SCHEMA_VERSION, "status": "PUSH_OUTCOME_RECONCILED",
            "candidate_sha": candidate_sha, "version": version, "phase": phase, "run_ids": run_ids}


def _retry_eligibility(state_root: Path, phase: str, run_id: str) -> str:
    path = _retry_path(state_root, phase, run_id)
    if not path.is_file():
        return "eligible"
    try:
        retry = _read_json(path)
    except (OSError, json.JSONDecodeError):
        return "invalid"
    if not isinstance(retry, dict):
        return "invalid"
    if retry.get("retryable") is False or retry.get("eligibility") == "non_retryable":
        return "non_retryable"
    try:
        attempts = int(retry.get("attempts", 0))
    except (TypeError, ValueError):
        return "invalid"
    if attempts >= MAX_RETRY_ATTEMPTS:
        return "exhausted"
    try:
        next_eligible = datetime.fromisoformat(str(retry["next_eligible_at"]))
        return (
            "eligible"
            if datetime.now().astimezone() >= next_eligible
            else "deferred"
        )
    except (KeyError, TypeError, ValueError):
        return "invalid"


def _retry_eligible(state_root: Path, phase: str, run_id: str) -> bool:
    return _retry_eligibility(state_root, phase, run_id) == "eligible"


def _record_retry_failure(
    state_root: Path,
    phase: str,
    run_ids: list[str],
    error: Exception,
    evidence_path: Path,
    *,
    retryable: bool = True,
) -> None:
    for run_id in run_ids:
        path = _retry_path(state_root, phase, run_id)
        previous = _read_json(path) if path.is_file() else {}
        attempts = int(previous.get("attempts", 0)) + 1
        delay = RETRY_DELAY_SECONDS * (2 ** min(attempts - 1, 4))
        eligibility = (
            "non_retryable"
            if not retryable
            else "exhausted"
            if attempts >= MAX_RETRY_ATTEMPTS
            else "deferred"
        )
        _atomic_write_json(
            path,
            {
                "schema_version": SCHEMA_VERSION,
                "phase": phase,
                "run_id": run_id,
                "attempts": attempts,
                "max_attempts": MAX_RETRY_ATTEMPTS,
                "error_type": type(error).__name__,
                "error": str(error),
                "evidence": str(evidence_path),
                "last_attempt_at": _now(),
                "next_eligible_at": (datetime.now().astimezone() + timedelta(seconds=delay)).isoformat(timespec="seconds"),
                "eligibility": eligibility,
                "retryable": retryable,
                "candidate_preserved": True,
                "recovery_count": int(previous.get("recovery_count", 0)),
                "last_recovery_id": previous.get("last_recovery_id"),
            },
        )


@contextmanager
def _retry_recovery_lock(
    state_root: Path,
    *,
    dry_run: bool,
) -> Iterator[None]:
    if dry_run:
        yield
        return
    state_root.mkdir(parents=True, exist_ok=True)
    lock_path = state_root / "publisher.lock"
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PublishBlocked("publisher is busy") from error
        yield


def recover_create_review_quarantine(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    run_id: str,
    expected_quarantine_reason: str,
    reason: str,
    expected_recovery_digest: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """以 reviewer-only 重驗證證據解除單一 create review quarantine。"""
    normalized = _normalize_exact_run_ids([run_id])
    assert normalized is not None
    run_id = next(iter(normalized))
    expected_quarantine_reason = expected_quarantine_reason.strip()
    reason = reason.strip()
    if expected_quarantine_reason != REVIEWER_QUARANTINE_REASON:
        raise PublishBlocked("review quarantine recovery reason is not supported")
    if len(reason) < 8 or len(reason) > 500:
        raise PublishBlocked("review quarantine recovery reason length is invalid")

    with _retry_recovery_lock(state_root, dry_run=dry_run):
        _assert_no_unresolved_push(state_root)
        ledger_path = _ledger_path(state_root)
        ledger = _load_ledger(state_root)
        ledger_bytes = ledger_path.read_bytes() if ledger_path.is_file() else b""
        matching_quarantines = [
            item
            for item in ledger["quarantined_runs"]
            if str(item.get("run_id")) == run_id
        ]
        if len(matching_quarantines) != 1:
            raise PublishBlocked(
                f"review quarantine recovery requires one quarantine: {run_id}"
            )
        quarantine = matching_quarantines[0]
        if str(quarantine.get("reason") or "") != expected_quarantine_reason:
            raise PublishBlocked(
                f"review quarantine recovery reason differs: {run_id}"
            )

        state_paths: list[Path] = []
        for state_path in _run_files(queue_root):
            try:
                if str(_read_json(state_path).get("run_id") or "") == run_id:
                    state_paths.append(state_path)
            except (OSError, json.JSONDecodeError):
                continue
        if len(state_paths) != 1:
            raise PublishBlocked(
                f"review quarantine recovery requires one queue state: {run_id}"
            )
        state_path = state_paths[0]
        state_bytes = state_path.read_bytes()
        state, candidate, review = _load_completed_run(state_path)
        if candidate.get("mode") != "create":
            raise PublishBlocked(
                f"review quarantine recovery requires create mode: {run_id}"
            )
        if not _review_is_clean_approve(review):
            raise PublishBlocked(
                f"review quarantine recovery reviewer approval is not clean: {run_id}"
            )
        article_ids = sorted(str(article["id"]) for article in candidate["articles"])
        lifecycle = _ledger_run_lifecycle(
            ledger,
            run_id=run_id,
            article_ids=article_ids,
        )
        if lifecycle is not None:
            raise PublishBlocked(
                f"review quarantine recovery run already has lifecycle: {run_id}"
            )
        reference_articles = pipeline.load_publication_reference_corpus(repo_root)
        findings = (
            pipeline.quality_findings(
                candidate["articles"],
                reference_articles=reference_articles,
            )
            if reference_articles
            else pipeline.quality_findings(candidate["articles"])
        )
        if findings:
            raise PublishBlocked(
                f"review quarantine recovery candidate no longer passes policy: {run_id}"
            )

        run_dir = Path(str(state["run_dir"]))
        result = state.get("result") if isinstance(state.get("result"), dict) else {}
        candidate_path = Path(str(result.get("candidate") or run_dir / "candidate.json"))
        review_path = run_dir / "review.json"
        source_review_path = run_dir / "review-existing-source.json"
        rereview_receipt_path = run_dir / "review-existing-receipt.json"
        for path, label in (
            (candidate_path, "candidate"),
            (review_path, "review"),
            (source_review_path, "source review"),
            (rereview_receipt_path, "reviewer receipt"),
        ):
            if not path.is_file():
                raise PublishBlocked(
                    f"review quarantine recovery {label} is missing: {run_id}"
                )
        candidate_bytes = candidate_path.read_bytes()
        review_bytes = review_path.read_bytes()
        source_review_bytes = source_review_path.read_bytes()
        rereview_receipt_bytes = rereview_receipt_path.read_bytes()
        source_review = json.loads(source_review_bytes)
        pipeline.validate_review(source_review, candidate["articles"])
        if _review_is_clean_approve(source_review):
            raise PublishBlocked(
                f"review quarantine recovery source review was already clean: {run_id}"
            )
        rereview_receipt = json.loads(rereview_receipt_bytes)
        candidate_sha256 = hashlib.sha256(
            pipeline.compact_json_bytes(candidate)
        ).hexdigest()
        source_review_sha256 = _bytes_sha256(source_review_bytes)
        review_sha256 = _bytes_sha256(review_bytes)
        if (
            rereview_receipt.get("schema_version") != SCHEMA_VERSION
            or rereview_receipt.get("operation") != "review-existing"
            or rereview_receipt.get("run_id") != run_id
            or rereview_receipt.get("mode") != "create"
            or rereview_receipt.get("candidate_sha256") != candidate_sha256
            or rereview_receipt.get("source_review_sha256") != source_review_sha256
            or rereview_receipt.get("review_sha256") != review_sha256
        ):
            raise PublishBlocked(
                f"review quarantine recovery reviewer receipt differs: {run_id}"
            )

        recovery_digest = hashlib.sha256(
            pipeline.compact_json_bytes(
                {
                    "run_id": run_id,
                    "expected_quarantine_reason": expected_quarantine_reason,
                    "reason": reason,
                    "quarantine": quarantine,
                    "ledger_sha256": _bytes_sha256(ledger_bytes),
                    "state_sha256": _bytes_sha256(state_bytes),
                    "candidate_file_sha256": _bytes_sha256(candidate_bytes),
                    "candidate_sha256": candidate_sha256,
                    "review_sha256": review_sha256,
                    "source_review_sha256": source_review_sha256,
                    "rereview_receipt_sha256": _bytes_sha256(
                        rereview_receipt_bytes
                    ),
                }
            )
        ).hexdigest()
        if dry_run:
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "dry-run",
                "operation": "recover-create-review-quarantine",
                "mutation_permitted": False,
                "run_id": run_id,
                "recovery_digest": recovery_digest,
            }
        if expected_recovery_digest != recovery_digest:
            raise PublishBlocked(
                "review quarantine recovery state differs from approved dry-run"
            )
        for path, expected in (
            (state_path, state_bytes),
            (candidate_path, candidate_bytes),
            (review_path, review_bytes),
            (source_review_path, source_review_bytes),
            (rereview_receipt_path, rereview_receipt_bytes),
        ):
            if path.read_bytes() != expected:
                raise PublishBlocked(
                    f"review quarantine recovery input changed before mutation: {run_id}"
                )
        if ledger_path.read_bytes() != ledger_bytes:
            raise PublishBlocked("review quarantine recovery ledger changed before mutation")

        recovery_id = recovery_digest[:20]
        recovery_receipt_path = (
            state_root
            / "evidence"
            / "review-quarantine-recovery"
            / f"{recovery_id}-{run_id}.json"
        )
        recovery_receipt = {
            "schema_version": SCHEMA_VERSION,
            "status": "RECOVERY_AUTHORIZED",
            "operation": "recover-create-review-quarantine",
            "recovery_id": recovery_id,
            "run_id": run_id,
            "reason": reason,
            "quarantine": quarantine,
            "candidate_sha256": candidate_sha256,
            "source_review_sha256": source_review_sha256,
            "review_sha256": review_sha256,
            "reviewer_receipt_sha256": _bytes_sha256(rereview_receipt_bytes),
            "authorized_at": _now(),
        }
        _atomic_write_json(recovery_receipt_path, recovery_receipt)
        ledger["quarantined_runs"] = [
            item
            for item in ledger["quarantined_runs"]
            if str(item.get("run_id")) != run_id
        ]
        _atomic_write_json(ledger_path, ledger)
        if any(
            str(item.get("run_id")) == run_id
            for item in _load_ledger(state_root)["quarantined_runs"]
        ):
            raise PublishBlocked(
                f"review quarantine recovery ledger readback failed: {run_id}"
            )
        recovery_receipt["status"] = "RECOVERED"
        recovery_receipt["completed_at"] = _now()
        _atomic_write_json(recovery_receipt_path, recovery_receipt)
        if _read_json(recovery_receipt_path).get("status") != "RECOVERED":
            raise PublishBlocked(
                f"review quarantine recovery receipt readback failed: {run_id}"
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "RECOVERED",
            "operation": "recover-create-review-quarantine",
            "run_id": run_id,
            "receipt": str(recovery_receipt_path),
        }


def recover_exhausted_create_retries(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    run_ids: list[str],
    expected_error: str,
    reason: str,
    expected_recovery_digest: str | None = None,
    dry_run: bool = False,
    phase: str = "create",
    expected_quarantine_reason: str | None = None,
) -> dict[str, Any]:
    """驗證並恢復指定 create/rewrite run 的 retry budget，同時保存可稽核 receipt。"""
    if phase not in {"create", "rewrite"}:
        raise PublishBlocked("retry recovery phase is invalid")
    candidate_mode = "create" if phase == "create" else "rewrite_existing_body"
    ledger_key = "published_runs" if phase == "create" else "rewrite_released_runs"
    normalized_run_ids = [run_id.strip() for run_id in run_ids if run_id.strip()]
    if not normalized_run_ids or len(normalized_run_ids) != len(set(normalized_run_ids)):
        raise PublishBlocked("retry recovery run ids are empty or duplicated")
    expected_error = expected_error.strip()
    reason = reason.strip()
    if not expected_error:
        raise PublishBlocked("retry recovery expected error is required")
    if len(reason) < 8 or len(reason) > 500:
        raise PublishBlocked("retry recovery reason length is invalid")

    with _retry_recovery_lock(state_root, dry_run=dry_run):
        _assert_no_unresolved_push(state_root)
        ledger = _load_ledger(state_root)
        published = {str(item.get("run_id")) for item in ledger[ledger_key]}
        ledger_path = _ledger_path(state_root)
        ledger_bytes = ledger_path.read_bytes() if ledger_path.is_file() else b""
        quarantines = {
            str(item.get("run_id")): item for item in ledger["quarantined_runs"]
        }
        reference_articles = pipeline.load_publication_reference_corpus(repo_root)
        states_by_run: dict[str, list[Path]] = {
            run_id: [] for run_id in normalized_run_ids
        }
        for state_path in _run_files(queue_root):
            try:
                run_id = str(_read_json(state_path).get("run_id") or "")
            except (OSError, json.JSONDecodeError):
                continue
            if run_id in states_by_run:
                states_by_run[run_id].append(state_path)

        validated: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        for run_id in normalized_run_ids:
            if run_id in published:
                raise PublishBlocked(f"retry recovery run already published: {run_id}")
            quarantine = quarantines.get(run_id)
            if quarantine is not None and (
                phase != "rewrite"
                or str(quarantine.get("reason") or "") != str(expected_quarantine_reason or "")
            ):
                raise PublishBlocked(f"retry recovery run is quarantined: {run_id}")
            if _policy_rejection_path(state_root, phase, run_id).exists():
                raise PublishBlocked(
                    f"retry recovery run has terminal policy rejection: {run_id}"
                )
            state_paths = states_by_run[run_id]
            if len(state_paths) != 1:
                raise PublishBlocked(
                    f"retry recovery requires one queue state for {run_id}"
                )
            state, candidate, review = _load_completed_run(state_paths[0])
            if candidate.get("mode") != candidate_mode:
                raise PublishBlocked(
                    f"retry recovery mode differs from {phase}: {run_id}"
                )
            if not _review_is_clean_approve(review):
                raise PublishBlocked(
                    f"retry recovery reviewer approval is not clean: {run_id}"
                )
            if phase == "rewrite":
                brief = _load_rewrite_brief(Path(str(state["run_dir"])), run_id)
                findings = _rewrite_findings_for_run(
                    candidate,
                    brief,
                    reference_articles=reference_articles,
                )
            else:
                findings = (
                    pipeline.quality_findings(
                        candidate["articles"],
                        reference_articles=reference_articles,
                    )
                    if reference_articles
                    else pipeline.quality_findings(candidate["articles"])
                )
            if findings:
                raise PublishBlocked(
                    f"retry recovery candidate no longer passes policy: {run_id}"
                )

            retry_path = _retry_path(state_root, phase, run_id)
            if not retry_path.is_file():
                raise PublishBlocked(
                    f"retry recovery record is missing: {run_id}"
                )
            retry_bytes = retry_path.read_bytes()
            retry = json.loads(retry_bytes)
            if (
                retry.get("schema_version") != SCHEMA_VERSION
                or retry.get("phase") != phase
                or retry.get("run_id") != run_id
            ):
                raise PublishBlocked(
                    f"retry recovery record contract is invalid: {run_id}"
                )
            if (
                retry.get("eligibility") != "exhausted"
                or int(retry.get("attempts", -1)) < MAX_RETRY_ATTEMPTS
                or int(retry.get("max_attempts", -1)) != MAX_RETRY_ATTEMPTS
            ):
                raise PublishBlocked(
                    f"retry recovery record is not exhausted: {run_id}"
                )
            if retry.get("candidate_preserved") is not True:
                raise PublishBlocked(
                    f"retry recovery candidate preservation is not proven: {run_id}"
                )
            if str(retry.get("error") or "") != expected_error:
                raise PublishBlocked(
                    f"retry error differs from operator expectation: {run_id}"
                )

            evidence_path = Path(str(retry.get("evidence") or "")).resolve()
            if (
                not evidence_path.is_relative_to(state_root.resolve())
                or not evidence_path.is_file()
            ):
                raise PublishBlocked(
                    f"retry recovery evidence path is invalid: {run_id}"
                )
            failure_bytes = evidence_path.read_bytes()
            failure = json.loads(failure_bytes)
            if (
                failure.get("status") != "FAILED_RECOVERED"
                or failure.get("phase") != phase
                or failure.get("repo_recovered") is not True
                or failure.get("status_after_recovery") not in (None, [])
                or failure.get("concurrent_write_conflicts") not in (None, [])
            ):
                raise PublishBlocked(
                    f"retry failure evidence is not fully recovered: {run_id}"
                )
            if failure.get("retry_status") != "candidate_preserved":
                raise PublishBlocked(
                    f"retry candidate preservation is not proven: {run_id}"
                )
            if failure.get("error_type") != retry.get("error_type"):
                raise PublishBlocked(
                    f"retry failure type is not bound to record: {run_id}"
                )
            if run_id not in {
                str(item) for item in failure.get("run_ids", [])
            }:
                raise PublishBlocked(
                    f"retry failure evidence is not bound to run: {run_id}"
                )
            validated.append(
                {
                    "run_id": run_id,
                    "retry_path": retry_path,
                    "retry": retry,
                    "retry_bytes": retry_bytes,
                    "failure_evidence": evidence_path,
                    "failure_bytes": failure_bytes,
                    "state_path": state_paths[0],
                    "candidate_sha256": hashlib.sha256(
                        pipeline.compact_json_bytes(candidate)
                    ).hexdigest(),
                    "quarantine": quarantine,
                }
            )
            candidates.append(candidate)

        if phase == "create":
            _assert_batch_unique(candidates)
        else:
            rewrite_ids = [
                str(article["article_id"])
                for candidate in candidates
                for article in candidate["articles"]
            ]
            rewrite_body_hashes = [
                pipeline.body_sha256(article["bodySections"])
                for candidate in candidates
                for article in candidate["articles"]
            ]
            if (
                len(rewrite_ids) != len(set(rewrite_ids))
                or len(rewrite_body_hashes) != len(set(rewrite_body_hashes))
            ):
                raise PublishBlocked("retry recovery rewrite batch is not unique")
        recovery_digest = hashlib.sha256(
            pipeline.compact_json_bytes(
                {
                    "expected_error": expected_error,
                    "phase": phase,
                    "reason": reason,
                    "runs": [
                        {
                            "run_id": item["run_id"],
                            "source_retry_sha256": _bytes_sha256(
                                item["retry_bytes"]
                            ),
                            "source_failure_sha256": _bytes_sha256(
                                item["failure_bytes"]
                            ),
                            "candidate_sha256": item["candidate_sha256"],
                            "quarantine": item["quarantine"],
                        }
                        for item in validated
                    ],
                }
            )
        ).hexdigest()
        if dry_run:
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "dry-run",
                "operation": f"recover-exhausted-{phase}-retries",
                "mutation_permitted": False,
                "recoverable_runs": normalized_run_ids,
                "expected_error": expected_error,
                "recovery_digest": recovery_digest,
            }
        if expected_recovery_digest != recovery_digest:
            raise PublishBlocked(
                "retry recovery state differs from approved dry-run"
            )

        for item in validated:
            run_id = str(item["run_id"])
            retry_path = Path(item["retry_path"])
            if (
                retry_path.read_bytes() != item["retry_bytes"]
                or Path(item["failure_evidence"]).read_bytes()
                != item["failure_bytes"]
            ):
                raise PublishBlocked(
                    f"retry recovery state changed before mutation: {run_id}"
                )
            _, current_candidate, _ = _load_completed_run(
                Path(item["state_path"])
            )
            if hashlib.sha256(
                pipeline.compact_json_bytes(current_candidate)
            ).hexdigest() != item["candidate_sha256"]:
                raise PublishBlocked(
                    f"retry recovery candidate changed before mutation: {run_id}"
                )
        if ledger_path.is_file() and ledger_path.read_bytes() != ledger_bytes:
            raise PublishBlocked("retry recovery ledger changed before mutation")

        recovered_runs: list[str] = []
        receipts: list[str] = []
        for item in validated:
            run_id = str(item["run_id"])
            retry_path = Path(item["retry_path"])
            retry = dict(item["retry"])
            source_retry_sha256 = _bytes_sha256(item["retry_bytes"])
            recovered_at = _now()
            recovery_id = hashlib.sha256(
                (
                    f"{phase}:{run_id}:{source_retry_sha256}:"
                    f"{recovered_at}:{reason}"
                ).encode("utf-8")
            ).hexdigest()[:20]
            receipt_path = (
                state_root
                / "evidence"
                / "retry-recovery"
                / f"{recovery_id}-{retry_path.stem}.json"
            )
            receipt = {
                "schema_version": SCHEMA_VERSION,
                "status": "RECOVERY_AUTHORIZED",
                "operation": f"recover-exhausted-{phase}-retry",
                "recovery_id": recovery_id,
                "phase": phase,
                "run_id": run_id,
                "reason": reason,
                "expected_error": expected_error,
                "source_retry_sha256": source_retry_sha256,
                "source_failure_evidence": str(item["failure_evidence"]),
                "candidate_sha256": item["candidate_sha256"],
                "recovered_quarantine": item["quarantine"],
                "authorized_at": recovered_at,
            }
            _atomic_write_json(receipt_path, receipt)
            _atomic_write_json(
                retry_path,
                {
                    "schema_version": SCHEMA_VERSION,
                    "phase": phase,
                    "run_id": run_id,
                    "attempts": 0,
                    "max_attempts": MAX_RETRY_ATTEMPTS,
                    "error_type": "OperatorRecovery",
                    "error": reason,
                    "evidence": str(receipt_path),
                    "last_attempt_at": retry.get("last_attempt_at"),
                    "next_eligible_at": datetime.now()
                    .astimezone()
                    .isoformat(timespec="seconds"),
                    "eligibility": "recovered",
                    "candidate_preserved": True,
                    "recovered_from_retry_sha256": source_retry_sha256,
                    "recovery_count": int(retry.get("recovery_count", 0)) + 1,
                    "last_recovery_id": recovery_id,
                    "recovered_at": recovered_at,
                },
            )
            receipt["status"] = "RECOVERED"
            receipt["completed_at"] = _now()
            _atomic_write_json(receipt_path, receipt)
            recovered_runs.append(run_id)
            receipts.append(str(receipt_path))

        recovered_set = set(recovered_runs)
        if any(item["quarantine"] is not None for item in validated):
            ledger["quarantined_runs"] = [
                item for item in ledger["quarantined_runs"]
                if str(item.get("run_id")) not in recovered_set
            ]
            _write_json(ledger_path, ledger)

        return {
            "schema_version": SCHEMA_VERSION,
            "status": "RECOVERED",
            "operation": f"recover-exhausted-{phase}-retries",
            "recovered_runs": recovered_runs,
            "receipts": receipts,
        }


class _ReleaseTestChildEnvironment(dict[str, str]):
    """release gate 明示移除 runtime 身分後，不得被 transport 重新注入。"""


def _runtime_work_child_transport(
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[int, ...], dict[str, str] | None]:
    """讓必要子程序沿用既有 runtime work lease，不另造 lifecycle。"""
    if isinstance(env, _ReleaseTestChildEnvironment):
        return formal_runtime.runtime_work_pass_fds(), dict(env)
    lease_fds = formal_runtime.runtime_work_pass_fds()
    if not lease_fds:
        return (), None if env is None else dict(env)
    child_env = dict(os.environ if env is None else env)
    child_env["PANTHEON_RUNTIME_WORK_LEASE_FD"] = str(lease_fds[0])
    state_root = os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT")
    if state_root:
        child_env["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"] = state_root
    return lease_fds, child_env


def run_git(repo_root: Path, args: list[str], input_text: str | None = None) -> str:
    lease_fds, child_env = _runtime_work_child_transport()
    run_kwargs: dict[str, Any] = {}
    if lease_fds:
        run_kwargs["pass_fds"] = lease_fds
        run_kwargs["env"] = child_env
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        input=input_text,
        check=True,
        capture_output=True,
        text=True,
        **run_kwargs,
    ).stdout.strip()


def _repo_clean(repo_root: Path, git: GitRunner = run_git) -> bool:
    return git(repo_root, ["status", "--porcelain"], None) == ""


def runtime_checkout_patterns() -> list[str]:
    """只省略非執行依賴的歷史 artifacts；Git blob 全部保留。"""
    directories = {str(parent) for name in RUNTIME_ARTIFACT_PATHS
                   for parent in Path(name).parents if str(parent) not in {".", "artifacts"}}
    patterns = ["/*", "!/artifacts/*"]
    for directory in sorted(directories, key=lambda name: (len(Path(name).parts), name)):
        patterns.extend([f"/{directory}/", f"!/{directory}/*"])
    return [*patterns, *(f"/{name}" for name in RUNTIME_ARTIFACT_PATHS)]


def configure_runtime_checkout(repo_root: Path, git: GitRunner = run_git) -> None:
    git(repo_root, ["sparse-checkout", "set", "--no-cone", "--", *runtime_checkout_patterns()], None)
    # 首次 checkout 前可設定 pattern；空 index 不代表正式 ready。
    if git(repo_root, ["ls-files", "-v", "-z"], None):
        validate_runtime_checkout(repo_root, git)


def validate_runtime_checkout(repo_root: Path, git: GitRunner = run_git) -> None:
    """接受全量或固定精簡版，仍拒絕隱藏檔案及其他 index 省略。"""
    rows = [row for row in git(repo_root, ["ls-files", "-v", "-z"], None).split("\0") if row]
    sparse = git(repo_root, ["config", "--bool", "--default", "false", "core.sparseCheckout"], None) == "true"
    if not sparse:
        if rows and all(row.startswith("H ") for row in rows):
            # 未啟用 sparse 的全量 checkout 沿原契約。
            return
        raise PublishBlocked("actor index has hidden worktree changes")
    if git(repo_root, ["config", "--bool", "--default", "true", "core.sparseCheckoutCone"], None) != "false":
        raise PublishBlocked("actor index has hidden worktree changes")
    pattern_path = Path(git(repo_root, ["rev-parse", "--git-path", "info/sparse-checkout"], None))
    if not pattern_path.is_absolute():
        pattern_path = repo_root / pattern_path
    if pattern_path.read_text().splitlines() != runtime_checkout_patterns():
        raise PublishBlocked("actor runtime checkout patterns differ")
    for row in rows:
        flag, name = row[:2], row[2:]
        omitted = name.startswith("artifacts/") and name not in RUNTIME_ARTIFACT_PATHS
        if flag != ("S " if omitted else "H "):
            raise PublishBlocked("actor index has hidden worktree changes")
        if omitted and os.path.lexists(repo_root / name):
            raise PublishBlocked("actor skipped artifact has materialized content")
    for name in RUNTIME_ARTIFACT_PATHS:
        path = repo_root / name
        if not path.is_file() or path.is_symlink():
            raise PublishBlocked("actor required runtime artifact is missing")
        actual = git(repo_root, ["hash-object", "--no-filters", name], None)
        expected = git(repo_root, ["rev-parse", f"HEAD:{name}"], None)
        if actual != expected:
            raise PublishBlocked("actor required runtime artifact differs from fixed Git blob")


def deployment_preflight(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    expected_repo_root: Path,
    expected_queue_root: Path,
    expected_state_root: Path,
    expected_runtime_sha: str,
    expected_runtime_digest: str,
    push: bool,
    expected_push_mode: str,
    max_runs: int | None = None,
    expected_exact_run_ids: Iterable[str] | None = None,
    manifest_authority: dict[str, Any] | None = None,
    expected_manifest_digest: str | None = None,
    git: GitRunner = run_git,
) -> dict[str, Any]:
    """唯讀核對 publisher actor 與部署契約，不建立或搬動任何狀態。"""
    path_contract = (
        ("actor root", repo_root, expected_repo_root),
        ("queue root", queue_root, expected_queue_root),
        ("state root", state_root, expected_state_root),
    )
    for label, actual, expected in path_contract:
        if actual.resolve() != expected.resolve():
            raise PublishBlocked(f"publisher {label} differs from deployment contract")
    actual_push_mode = "push" if push else "no-push"
    if expected_push_mode not in {"push", "no-push"}:
        raise PublishBlocked("publisher expected push mode is invalid")
    if actual_push_mode != expected_push_mode:
        raise PublishBlocked(
            "publisher push mode differs from deployment contract"
        )
    selected_run_ids = _normalize_exact_run_ids(expected_exact_run_ids)
    if selected_run_ids is not None:
        if len(selected_run_ids) != 1:
            raise PublishBlocked("canary deployment requires one exact run id")
        if max_runs != 1:
            raise PublishBlocked("canary deployment requires --max-runs 1")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_runtime_sha):
        raise PublishBlocked("publisher expected runtime SHA is invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_runtime_digest):
        raise PublishBlocked("publisher expected runtime digest is invalid")
    if not _repo_clean(repo_root, git):
        raise PublishBlocked("publisher actor worktree is not clean")
    local_sha = git(repo_root, ["rev-parse", "HEAD"], None)
    if local_sha != expected_runtime_sha:
        raise PublishBlocked(
            "publisher runtime SHA differs from deployment contract"
        )
    actual_runtime_digest = runtime_manifest_digest(repo_root)
    if actual_runtime_digest != expected_runtime_digest:
        raise PublishBlocked(
            "publisher runtime digest differs from deployment contract"
        )
    if (manifest_authority is None) != (expected_manifest_digest is None):
        raise PublishBlocked("publisher manifest authority contract is incomplete")
    origin_main_sha: str | None = None
    if manifest_authority is not None and expected_manifest_digest is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", expected_manifest_digest):
            raise PublishBlocked("publisher expected manifest digest is invalid")
        authority_contract = {
            "actor_root": str(repo_root.resolve()),
            "actor_head": expected_runtime_sha,
            "runtime_digest": expected_runtime_digest,
            "manifest_digest": expected_manifest_digest,
        }
        if any(
            manifest_authority.get(field) != value
            for field, value in authority_contract.items()
        ):
            raise PublishBlocked(
                "publisher manifest authority differs from deployment contract"
            )
    else:
        origin_main_sha = git(repo_root, ["rev-parse", "origin/main"], None)
        if local_sha != origin_main_sha:
            merge_base = git(
                repo_root,
                ["merge-base", local_sha, origin_main_sha],
                None,
            )
            if merge_base != local_sha:
                raise PublishBlocked(
                    "origin/main is not a descendant of publisher runtime SHA"
                )
            runtime_drift = git(
                repo_root,
                [
                    "diff",
                    "--name-only",
                    local_sha,
                    origin_main_sha,
                    "--",
                    *TRANSACTION_RUNTIME_PATHS,
                ],
                None,
            ).splitlines()
            if runtime_drift:
                raise PublishBlocked(
                    "publisher runtime differs from origin/main: "
                    + ", ".join(runtime_drift)
                )
    result = {
        "schema_version": SCHEMA_VERSION,
        "status": "ready",
        "operation": "deployment-preflight",
        "mode": "read-only",
        "dry_run": True,
        "mutation_permitted": False,
        "actor": "matched",
        "queue": "matched",
        "state": "matched",
        "runtime_sha": local_sha,
        "runtime_manifest_schema_version": RUNTIME_MANIFEST_SCHEMA_VERSION,
        "runtime_digest": actual_runtime_digest,
        "push_mode": actual_push_mode,
    }
    if manifest_authority is not None:
        result["authority_mode"] = "manifest"
        result["manifest_digest"] = expected_manifest_digest
    else:
        result["origin_main_sha"] = origin_main_sha
    if selected_run_ids is not None:
        result["exact_run_ids"] = sorted(selected_run_ids)
        result["max_runs"] = max_runs
    return result


def _assert_clean_origin_head(repo_root: Path, git: GitRunner = run_git) -> str:
    git(repo_root, ["fetch", "origin", "main"], None)
    if not _repo_clean(repo_root, git):
        raise PublishBlocked("repo worktree is not clean")
    local = git(repo_root, ["rev-parse", "HEAD"], None)
    remote = git(repo_root, ["rev-parse", "origin/main"], None)
    if local != remote:
        raise PublishBlocked(f"local HEAD differs from origin/main: {local[:12]} != {remote[:12]}")
    return local


_STOPPED_PROOF_SOURCES = ("scripts/pantheon_content_runtime_manifest.py", "scripts/pantheon_runtime_activation.py",
                          "scripts/pantheon_content_capacity_guard.py")


def _check_stopped_exact_base(binding: _StoppedExactPublication, base: str) -> None:
    """文章提交可前進；歷史核對及 SH 准入的程式須與執行端相同。"""
    if run_git(binding.actor, ["merge-base", binding.head, base], None) != binding.head:
        raise PublishBlocked("停止交接的交易 base 非 expected HEAD 後代")
    if run_git(binding.actor, ["diff", "--name-only", binding.head, base, "--", *_STOPPED_PROOF_SOURCES], None):
        raise PublishBlocked("停止交接的證據驗證程式已漂移")


def _assert_transaction_runtime_matches(repo_root: Path, transaction_root: Path) -> None:
    """避免 lagging actor 用舊 publisher runtime 操作較新的 origin/main。"""
    actor_manifest = runtime_manifest(repo_root)
    transaction_manifest = runtime_manifest(transaction_root)
    actor_digest = _runtime_manifest_digest(actor_manifest)
    transaction_digest = _runtime_manifest_digest(transaction_manifest)
    if _STOPPED_EXACT.get() is not None and any(
        (repo_root / path).read_bytes() != (transaction_root / path).read_bytes()
        for path in _STOPPED_PROOF_SOURCES
    ):
        raise PublishBlocked("停止交接交易的證據驗證程式不同")
    if actor_manifest != transaction_manifest or actor_digest != transaction_digest:
        raise PublishBlocked(
            "publisher actor runtime digest differs from origin/main; "
            "deploy actor before publishing"
        )


@contextmanager
def _transaction_lifecycle_lock(
    repo_root: Path,
    git: GitRunner = run_git,
    operation_trace: OperationTraceRecorder | None = None,
    sandbox_authority: TrustedSandboxDirectoryAuthority | None = None,
    *,
    blocking: bool = False,
) -> Iterator[None]:
    """序列化 transaction 建立／回收與最後的 shared Git mutation。"""
    lock_path = _repo_lock_path(
        repo_root,
        git,
        operation_trace,
        sandbox_authority,
    ).with_name(
        "agy-content-publisher.lifecycle.lock"
    )
    if operation_trace is None:
        lock_context = lock_path.open("a+")
    elif sandbox_authority is not None:
        try:
            relative_lock_path = lock_path.relative_to(sandbox_authority.root)
        except ValueError as error:
            raise FilesystemAuthorityError(
                "sandbox relative target escaped sandbox"
            ) from error
        lock_context = operation_trace.record_path_operation(
            "filesystem-lock-open",
            lock_path,
            lambda: os.fdopen(
                sandbox_authority.open_file(
                    relative_lock_path,
                    flags=os.O_RDWR | os.O_CREAT,
                    mode=0o600,
                ),
                "a+",
            ),
        )
    else:
        lock_context = operation_trace.record_path_operation(
            "filesystem-lock-open",
            lock_path,
            lambda: lock_path.open("a+"),
        )
    with lock_context as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise TransactionLifecycleBusy("publisher transaction is busy") from error
        yield


@contextmanager
def _transaction_worktree_lease(
    transaction_parent: Path,
    operation_trace: OperationTraceRecorder | None = None,
    sandbox_authority: TrustedSandboxDirectoryAuthority | None = None,
) -> Iterator[bool]:
    """以 OS flock 保護鎖外建置；程序退出後自動釋放，下一輪可回收。"""
    path = transaction_parent / ".active.lock"

    def open_lease() -> int:
        if sandbox_authority is not None:
            return sandbox_authority.open_file(
                path.relative_to(sandbox_authority.root),
                flags=os.O_RDWR | os.O_CREAT,
                mode=0o600,
            )
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)

    fd = (
        open_lease() if operation_trace is None else
        operation_trace.record_path_operation("filesystem-lock-open", path, open_lease)
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _cleanup_stale_transaction_worktrees(
    repo_root: Path,
    state_root: Path,
    git: GitRunner = run_git,
    *,
    operation_trace: OperationTraceRecorder | None = None,
    sandbox_authority: TrustedSandboxDirectoryAuthority | None = None,
) -> list[Path]:
    """只回收專用 state root 直屬的 transaction 暫存 worktree。"""
    if sandbox_authority is not None:
        return _cleanup_stale_transaction_worktrees_with_authority(
            repo_root,
            state_root,
            git,
            operation_trace=operation_trace,
            sandbox_authority=sandbox_authority,
        )
    cleaned: list[Path] = []
    for transaction_parent in sorted(state_root.iterdir()):
        if (
            not transaction_parent.is_dir()
            or transaction_parent.is_symlink()
            or re.fullmatch(r"transaction-[A-Za-z0-9_-]+", transaction_parent.name)
            is None
        ):
            continue
        with _transaction_worktree_lease(
            transaction_parent, operation_trace, sandbox_authority
        ) as inactive:
            if not inactive:
                continue
            transaction_root = transaction_parent / "repo"
            if transaction_root.exists():
                try:
                    git(
                        repo_root,
                        ["worktree", "remove", "--force", str(transaction_root)],
                        None,
                    )
                except Exception:
                    shutil.rmtree(transaction_root, ignore_errors=True)
            shutil.rmtree(transaction_parent, ignore_errors=True)
            if transaction_parent.exists():
                raise PublishBlocked(
                    f"stale transaction cleanup failed: {transaction_parent}"
                )
            cleaned.append(transaction_parent)
    if cleaned:
        git(repo_root, ["worktree", "prune"], None)
    return cleaned


def _cleanup_stale_transaction_worktrees_with_authority(
    repo_root: Path,
    state_root: Path,
    git: GitRunner,
    *,
    operation_trace: OperationTraceRecorder | None,
    sandbox_authority: TrustedSandboxDirectoryAuthority,
) -> list[Path]:
    """透過 held sandbox fd 清理 stale transaction，避免 post-lock parent swap。"""
    try:
        state_relative = state_root.relative_to(sandbox_authority.root)
    except ValueError as error:
        raise FilesystemAuthorityError(
            "sandbox relative target escaped sandbox"
        ) from error
    cleaned: list[Path] = []
    for transaction_name, entry_kind in sandbox_authority.list_directory_entries(
        state_relative
    ):
        if re.fullmatch(r"transaction-[A-Za-z0-9_-]+", transaction_name) is None:
            continue
        if entry_kind != "directory":
            raise FilesystemAuthorityError(
                "stale transaction cleanup target is not a directory"
            )
        transaction_relative = state_relative / transaction_name
        transaction_parent = state_root / transaction_name
        with _transaction_worktree_lease(
            transaction_parent, operation_trace, sandbox_authority
        ) as inactive:
            if not inactive:
                continue
            transaction_root = transaction_parent / "repo"
            transaction_root_relative = transaction_relative / "repo"
            if sandbox_authority.exists(transaction_root_relative):
                try:
                    git(
                        repo_root,
                        ["worktree", "remove", "--force", str(transaction_root)],
                        None,
                    )
                except Exception:
                    if operation_trace is None:
                        sandbox_authority.remove_tree(transaction_root_relative)
                    else:
                        operation_trace.record_path_operation(
                            "filesystem-stale-transaction-repo-remove",
                            transaction_root,
                            lambda: sandbox_authority.remove_tree(
                                transaction_root_relative
                            ),
                        )
            if operation_trace is None:
                sandbox_authority.remove_tree(transaction_relative)
            else:
                operation_trace.record_path_operation(
                    "filesystem-stale-transaction-remove",
                    transaction_parent,
                    lambda: sandbox_authority.remove_tree(transaction_relative),
                )
            if sandbox_authority.exists(transaction_relative):
                raise PublishBlocked(
                    f"stale transaction cleanup failed: {transaction_parent}"
                )
            cleaned.append(transaction_parent)
    if cleaned:
        git(repo_root, ["worktree", "prune"], None)
    return cleaned


@contextmanager
def _transaction_worktree_or_busy(repo_root: Path, state_root: Path) -> Iterator[Path | None]:
    """只在進入原交易前讓位；payload 與離開交易的錯誤原樣傳出。"""
    with ExitStack() as scopes:
        try:
            transaction_root = scopes.enter_context(_isolated_transaction_worktree(repo_root, state_root))
        except TransactionLifecycleBusy:
            transaction_root = None
        yield transaction_root


@contextmanager
def _isolated_transaction_worktree(
    repo_root: Path,
    state_root: Path,
    git: GitRunner = run_git,
    *,
    operation_trace: OperationTraceRecorder | None = None,
    sandbox_authority: TrustedSandboxDirectoryAuthority | None = None,
    transaction_name: str | None = None,
) -> Iterator[Path]:
    """從最新 origin/main 建立單輪隔離 worktree，正式 actor 全程唯讀。"""
    if sandbox_authority is None:
        state_root.mkdir(parents=True, exist_ok=True)
    else:
        sandbox_authority.makedirs(state_root.relative_to(sandbox_authority.root))
    with ExitStack() as lifetime:
        with _transaction_lifecycle_lock(
            repo_root,
            git,
            operation_trace,
            sandbox_authority,
        ):
            _cleanup_stale_transaction_worktrees(
                repo_root,
                state_root,
                git,
                operation_trace=operation_trace,
                sandbox_authority=sandbox_authority,
            )
            git(repo_root, ["fetch", "origin", "main"], None)
            if not _repo_clean(repo_root, git):
                raise PublishBlocked("publisher actor worktree is not clean")
            remote_sha = git(repo_root, ["rev-parse", "origin/main"], None)
            if stopped := _STOPPED_EXACT.get():
                _check_stopped_exact_base(stopped, remote_sha)
            if transaction_name is None:
                transaction_parent = Path(
                    tempfile.mkdtemp(prefix="transaction-", dir=state_root)
                )
            else:
                if not re.fullmatch(r"transaction-[0-9a-f]{24}", transaction_name):
                    raise PublishBlocked("transaction operation identity is invalid")
                transaction_parent = state_root / transaction_name
                if transaction_parent.exists():
                    raise PublishBlocked("publisher transaction worktree is active")
                if operation_trace is None:
                    transaction_parent.mkdir(mode=0o700)
                elif sandbox_authority is not None:
                    operation_trace.record_path_operation(
                        "filesystem-transaction-create",
                        transaction_parent,
                        lambda: sandbox_authority.makedirs(
                            transaction_parent.relative_to(sandbox_authority.root)
                        ),
                    )
                else:
                    operation_trace.record_path_operation(
                        "filesystem-transaction-create",
                        transaction_parent,
                        lambda: transaction_parent.mkdir(mode=0o700),
                    )
            if not lifetime.enter_context(_transaction_worktree_lease(
                transaction_parent, operation_trace, sandbox_authority
            )):
                raise PublishBlocked("publisher transaction worktree is active")
        transaction_root = transaction_parent / "repo"
        added = False
        try:
            with _transaction_lifecycle_lock(repo_root, git, operation_trace, sandbox_authority):
                git(
                    repo_root,
                    ["worktree", "add", "--detach", str(transaction_root), remote_sha],
                    None,
                )
                added = True
            _assert_transaction_runtime_matches(repo_root, transaction_root)
            actor_venv = repo_root / ".venv"
            transaction_venv = transaction_root / ".venv"
            if (
                operation_trace is None
                and actor_venv.is_dir()
                and not transaction_venv.exists()
            ):
                transaction_venv.symlink_to(actor_venv, target_is_directory=True)
            actor_node_modules = repo_root / "node_modules"
            transaction_node_modules = transaction_root / "node_modules"
            if (
                operation_trace is None
                and actor_node_modules.is_dir()
                and not transaction_node_modules.exists()
            ):
                transaction_node_modules.mkdir()
                for dependency in actor_node_modules.iterdir():
                    (transaction_node_modules / dependency.name).symlink_to(
                        dependency,
                        target_is_directory=dependency.is_dir(),
                    )
            authority_token = _TRANSACTION_RUNTIME_AUTHORITY.set(
                (repo_root.resolve(strict=True), transaction_root.resolve(strict=True))
            )
            try:
                yield transaction_root
            finally:
                _TRANSACTION_RUNTIME_AUTHORITY.reset(authority_token)
        finally:
            # 回收只持短鎖；等待既有 mutation 結束，不以 busy 覆蓋發布結果。
            with _transaction_lifecycle_lock(
                repo_root, git, operation_trace, sandbox_authority, blocking=True
            ):
                if added:
                    try:
                        git(
                            repo_root,
                            ["worktree", "remove", "--force", str(transaction_root)],
                            None,
                        )
                    except Exception:
                        shutil.rmtree(transaction_root, ignore_errors=True)
                        git(repo_root, ["worktree", "prune"], None)
                if operation_trace is None:
                    shutil.rmtree(transaction_parent, ignore_errors=True)
                elif sandbox_authority is not None:
                    operation_trace.record_path_operation(
                        "filesystem-transaction-remove",
                        transaction_parent,
                        lambda: sandbox_authority.remove_tree(
                            transaction_parent.relative_to(sandbox_authority.root)
                        ),
                    )
                else:
                    operation_trace.record_path_operation(
                        "filesystem-transaction-remove",
                        transaction_parent,
                        lambda: shutil.rmtree(transaction_parent, ignore_errors=True),
                    )


def _git_paths(repo_root: Path, git: GitRunner, args: list[str]) -> list[str]:
    return [path for path in git(repo_root, args, None).split("\0") if path]


def _publisher_owned_path(relative: str) -> bool:
    return relative.startswith("app/web/") or relative in {
        "CHANGELOG.md",
        "package.json",
        "pyproject.toml",
        "tests/test_web.py",
    }


def _recover_failed_publish(
    repo_root: Path,
    state_root: Path,
    *,
    base_sha: str,
    phase: str,
    run_ids: list[str],
    error: Exception,
    git: GitRunner,
    journal: MutationJournal | None = None,
) -> Path:
    """保存失敗證據，只還原從乾淨 base 產生的本輪 repo 變更。"""
    with _publisher_writer_scope(repo_root, state_root, git, journal):
        failed_head = git(repo_root, ["rev-parse", "HEAD"], None)
        nonce = datetime.now().astimezone().isoformat(timespec="microseconds")
        suffix = hashlib.sha256(f"{phase}:{base_sha}:{nonce}".encode("utf-8")).hexdigest()[:10]
        evidence_dir = state_root / "evidence" / f"failed-{phase}-{suffix}"
        evidence_dir.mkdir(parents=True, exist_ok=False)
        status_before = git(repo_root, ["status", "--porcelain"], None)
        failure_attempt = evidence_dir / "failure-attempt.json"
        _atomic_write_json(
            failure_attempt,
            {
                "schema_version": SCHEMA_VERSION,
                "status": "RECOVERY_PENDING",
                "phase": phase,
                "run_ids": run_ids,
                "base_sha": base_sha,
                "failed_head": failed_head,
                "error_type": type(error).__name__,
                "error": str(error),
                "return_code": error.returncode if isinstance(error, subprocess.CalledProcessError) else None,
                "status_before_recovery": status_before.splitlines(),
                "mutation_started": bool(journal and journal.mutation_started),
                "write_set": journal.image_metadata() if journal else {},
                "recorded_at": _now(),
            },
        )
        recovery_result = evidence_dir / "recovery-result.json"
        cleanup_steps: list[dict[str, Any]] = []

        def record_step(step: str, status: str, **details: Any) -> None:
            cleanup_steps.append({"step": step, "status": status, **details, "recorded_at": _now()})
            _atomic_write_json(
                recovery_result,
                {
                    "schema_version": SCHEMA_VERSION,
                    "phase": phase,
                    "run_ids": run_ids,
                    "base_sha": base_sha,
                    "failed_head": failed_head,
                    "steps": cleanup_steps,
                },
            )

        if journal is not None:
            for target, private in journal.prepared_approvals.items():
                _write_json(evidence_dir / "prepare" / target.parent.name / "approval.json", _read_json(private))
        untracked: list[str] = []
        try:
            (evidence_dir / "working-tree.patch").write_text(
                git(repo_root, ["diff", "--binary", base_sha], None),
                encoding="utf-8",
            )
            untracked = _git_paths(repo_root, git, ["ls-files", "--others", "--exclude-standard", "-z"])
            for relative in untracked:
                source = repo_root / relative
                if not source.is_file():
                    continue
                target = evidence_dir / "untracked" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        except Exception as cleanup_error:
            record_step("archive-copy", "failed", error_type=type(cleanup_error).__name__, error=str(cleanup_error))
            raise
        record_step("archive-copy", "complete", untracked=untracked)

        created_tags: list[str] = []
        created_tag_objects: dict[str, str] = {}
        try:
            if failed_head != base_sha:
                created_tags = [
                    tag
                    for tag in git(repo_root, ["tag", "--points-at", failed_head], None).splitlines()
                    if re.fullmatch(r"v\d+\.\d+\.\d+", tag)
                ]
                # 有 journal 時只回收本輪確實建立的 ref；其他 worktree 的 tag 不屬於本輪。
                if journal is not None:
                    created_tags = sorted(journal.created_tags)
                    created_tag_objects = dict(journal.created_tags)
                else:
                    created_tag_objects = {tag: git(repo_root, ["rev-parse", f"refs/tags/{tag}"], None) for tag in created_tags}
                git(
                    repo_root,
                    ["update-ref", "-m", f"rollback failed {phase} publish", "HEAD", base_sha, failed_head],
                    None,
                )
        except Exception as cleanup_error:
            record_step("update-ref", "failed", error_type=type(cleanup_error).__name__, error=str(cleanup_error))
            raise
        record_step("update-ref", "complete", updated=failed_head != base_sha)

        changed_tracked = sorted(
            set(
                _git_paths(repo_root, git, ["diff", "--name-only", "-z", base_sha])
                + _git_paths(repo_root, git, ["diff", "--cached", "--name-only", "-z", base_sha])
            )
        )
        tracked = [relative for relative in changed_tracked if _publisher_owned_path(relative)]
        conflicts: list[str] = []
        restored: list[str] = []
        try:
            if journal and journal.mutation_started:
                for relative in sorted(
                    set(journal.pre_images) | set(journal.expected_post_images) | journal.unattributed_paths
                ):
                    current = journal._read(relative)
                    if relative in journal.unattributed_paths:
                        conflicts.append(relative)
                        continue
                    expected = journal.expected_post_images.get(relative)
                    if current != expected:
                        conflicts.append(relative)
                        continue
                    path = repo_root / relative
                    pre_image = journal.pre_images.get(relative)
                    if pre_image is None:
                        if path.is_file() or path.is_symlink():
                            path.unlink()
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(pre_image)
                    restored.append(relative)
                if restored:
                    git(repo_root, ["add", "-A"], None)
                    git(repo_root, ["reset", "-q", base_sha], None)
            elif tracked:
                git(repo_root, ["restore", f"--source={base_sha}", "--staged", "--worktree", "--", *tracked], None)
                restored.extend(tracked)
        except Exception as cleanup_error:
            record_step("restore", "failed", error_type=type(cleanup_error).__name__, error=str(cleanup_error))
            raise
        record_step("restore", "conflict" if conflicts else "complete", restored=restored, conflicts=conflicts)

        removed_untracked: list[str] = []
        try:
            if not journal:
                for relative in _git_paths(repo_root, git, ["ls-files", "--others", "--exclude-standard", "-z"]):
                    path = repo_root / relative
                    if _publisher_owned_path(relative) and (path.is_file() or path.is_symlink()):
                        path.unlink()
                        removed_untracked.append(relative)
        except Exception as cleanup_error:
            record_step("unlink", "failed", error_type=type(cleanup_error).__name__, error=str(cleanup_error))
            raise
        record_step("unlink", "complete", removed=removed_untracked)
        try:
            for tag in created_tags:
                if not re.fullmatch(r"[0-9a-f]{40}", created_tag_objects[tag]):
                    raise PublishBlocked("rollback tag object identity is invalid")
                git(repo_root, ["update-ref", "-d", f"refs/tags/{tag}", created_tag_objects[tag]], None)
        except Exception as cleanup_error:
            record_step("tag-delete", "failed", error_type=type(cleanup_error).__name__, error=str(cleanup_error))
            raise
        record_step("tag-delete", "complete", removed=created_tags)

        status_after = git(repo_root, ["status", "--porcelain"], None)
        evidence_path = evidence_dir / "failure.json"
        try:
            _write_json(
                evidence_path,
                {
                "schema_version": SCHEMA_VERSION,
                "status": "FAILED_RECOVERED" if not status_after else "FAILED_RECOVERY_INCOMPLETE",
                "phase": phase,
                "run_ids": run_ids,
                "base_sha": base_sha,
                "failed_head": failed_head,
                "error_type": type(error).__name__,
                "return_code": error.returncode if isinstance(error, subprocess.CalledProcessError) else None,
                "status_before_recovery": status_before.splitlines(),
                "status_after_recovery": status_after.splitlines(),
                "untracked_files_preserved": untracked,
                "publisher_owned_paths_restored": restored,
                "concurrent_write_conflicts": conflicts,
                "unknown_tracked_paths_preserved": [
                    relative for relative in changed_tracked if not _publisher_owned_path(relative)
                ],
                "removed_local_tags": created_tags,
                "repo_recovered": not status_after and not conflicts,
                "retry_status": "candidate_preserved",
                "recorded_at": _now(),
                },
            )
        except Exception as cleanup_error:
            record_step(
                "final-evidence-write",
                "failed",
                error_type=type(cleanup_error).__name__,
                error=str(cleanup_error),
                path=str(evidence_path),
            )
            raise
        record_step("final-evidence-write", "complete", path=str(evidence_path))
        if status_after or conflicts:
            raise PublishBlocked(f"{phase} publish recovery did not restore a clean repo; evidence: {evidence_path}") from error
        return evidence_path


def _resume_prepared_translation(
    repo_root: Path, queue_root: Path, state_root: Path, git: GitRunner,
    control: dict[str, Any],
    *, _mutation_journal: MutationJournal | None = None,
) -> dict[str, Any]:
    with _publisher_writer_scope(repo_root, state_root, git, _mutation_journal):
        _validate_formal_runtime(repo_root, queue_root, state_root)
        keys = set("schema_version status phase run_id stage_receipt_sha256 approved_candidate_file_sha256 approved_article_sha256 approved_review_file_sha256 formal_review_result_sha256 formal_job_id formal_request_sha256 replacement_of replacement_reason record_before_sha256 record_after_sha256 module_before_sha256 module_after_sha256 manifest_sha256 base_sha target_commit_sha version target_tag expected_remote_main_before expected_remote_tag_before publication_plan_digest ledger_path publish_evidence_path recorded_at".split())
        if set(control) != keys or control.get("schema_version") != SCHEMA_VERSION or control.get("status") != "PUSH_PREPARED" or control.get("phase") != "translation" or control.get("expected_remote_tag_before") is not None:
            raise PublishBlocked("prepared translation control is invalid")
        run_id = str(control["run_id"]); target = str(control["target_commit_sha"]); base = str(control["base_sha"])
        version = str(control["version"]); tag = str(control["target_tag"])
        if not re.fullmatch(r"[0-9a-f]{40}", target) or not re.fullmatch(r"[0-9a-f]{40}", base) or tag != f"v{version}" or control.get("expected_remote_main_before") != base:
            raise PublishBlocked("prepared translation Git identity is invalid")
        local_tag_object = git(repo_root, ["rev-parse", f"refs/tags/{tag}"], None)
        if git(repo_root, ["rev-parse", "HEAD"], None) != target or git(repo_root, ["rev-parse", f"{tag}^{{}}"], None) != target or git(repo_root, ["rev-parse", f"{target}^"], None) != base or not re.fullmatch(r"[0-9a-f]{40}", local_tag_object) or any(_publisher_owned_path(line[3:]) for line in git(repo_root, ["status", "--porcelain"], None).splitlines()):
            raise PublishBlocked("prepared translation local commit or tag differs")
        ledger_path = _ledger_path(state_root); ledger = _load_ledger(state_root)
        entries = [item for item in ledger["translation_published_runs"] if item.get("run_id") == run_id]
        if entries:
            state_paths = _selected_run_files(queue_root, state_root, "translation", frozenset({run_id}))
            if len(state_paths) != 1:
                raise PublishBlocked("prepared translation run is not uniquely sealed")
            state = _read_json(state_paths[0]); approved = multilingual.load_approved_edited_candidate_stage(Path(str(state.get("run_dir") or "")))
            seal = approved["seal"]
            if state.get("run_id") != run_id or _file_sha256(state_paths[0]) != seal.get("queue_state_sha256"):
                raise PublishBlocked("prepared translation queue identity differs")
            candidate = approved["candidate"]
            staged = {"receipt_sha256": approved["receipt_sha256"], **{key: seal[key] for key in ("terminal_owner", "public_replacement", "formal_job_id", "formal_request_sha256", "approved_candidate_file_sha256", "approved_article_sha256", "approved_review_file_sha256", "formal_review_result_sha256")}}
        else:
            ready = collect_ready_translation_runs(repo_root, queue_root, state_root, limit=1, exact_run_ids=[run_id])
            if len(ready) != 1:
                raise PublishBlocked("prepared translation run is not uniquely stageable")
            state, _brief, candidate, _review = ready[0]; staged = state.get("_approved_revision_stage") or {}
        replacement = staged.get("public_replacement") or {}
        multilingual._locale_replacement_plan(repo_root, replacement, candidate["articles"][0], run_id)
        expected = {
            "stage_receipt_sha256": staged.get("receipt_sha256"),
            "approved_candidate_file_sha256": staged.get("approved_candidate_file_sha256"),
            "approved_article_sha256": staged.get("approved_article_sha256"),
            "approved_review_file_sha256": staged.get("approved_review_file_sha256"),
            "formal_review_result_sha256": staged.get("formal_review_result_sha256"),
            "formal_job_id": staged.get("formal_job_id"), "formal_request_sha256": staged.get("formal_request_sha256"),
            "replacement_of": replacement.get("old_run_id"),
            "replacement_reason": (staged.get("terminal_owner") or {}).get("replacement_reason"),
            "record_before_sha256": replacement.get("old_record_sha256"),
            "record_after_sha256": replacement.get("replacement_record_sha256"),
            "module_before_sha256": replacement.get("module_before_sha256"),
            "module_after_sha256": replacement.get("module_after_sha256"),
            "manifest_sha256": replacement.get("manifest_sha256"),
        }
        if any(control.get(key) != value for key, value in expected.items()):
            raise PublishBlocked("prepared translation stage lineage differs")
        plan_digest = hashlib.sha256(pipeline.compact_json_bytes({
            "run_id": run_id, "stage_receipt_sha256": staged["receipt_sha256"],
            "replacement": replacement, "base_sha": base, "version": version, "target_tag": tag,
        })).hexdigest()
        evidence_path = state_root / "evidence" / f"translation-{version}" / "translation-evidence.json"
        if control.get("publication_plan_digest") != plan_digest or Path(str(control.get("ledger_path"))) != ledger_path or Path(str(control.get("publish_evidence_path"))) != evidence_path:
            raise PublishBlocked("prepared translation publication plan differs")
        entry, evidence = _translation_finalization_records(repo_root, git, control, candidate, replacement)
        if entries and entries != [entry]:
            raise PublishBlocked("prepared translation ledger differs")
        if not entries and evidence_path.exists(): raise PublishBlocked("translation evidence exists before ledger finalization")
        if entries:
            canonical_bytes = json.dumps(evidence, ensure_ascii=False, indent=2).encode() + b"\n"
            evidence_existed = evidence_path.is_file()
            if evidence_existed and evidence_path.read_bytes() != canonical_bytes:
                raise PublishBlocked("prepared translation evidence differs")
            if not evidence_path.exists():
                if evidence_path.is_symlink() or evidence_path.parent.is_symlink() or evidence_path.parent.resolve() != evidence_path.parent:
                    raise PublishBlocked("prepared translation evidence path is not canonical")
                _atomic_write_json(evidence_path, evidence)
                if evidence_path.read_bytes() != canonical_bytes:
                    raise PublishBlocked("prepared translation evidence write differs")
            _remove_prepared_control(state_root)
            return {**evidence, "status": "ALREADY_PUBLISHED"} if evidence_existed else evidence
        git(repo_root, ["fetch", "origin", "main"], None)
        remote_main = git(repo_root, ["rev-parse", "origin/main"], None)
        remote_text = git(repo_root, ["ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], None)
        tag_lines = [line.split() for line in remote_text.splitlines() if line.strip()]
        allowed_refs = {f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"}
        if any(len(line) != 2 or line[1] not in allowed_refs for line in tag_lines) or len(tag_lines) not in {0, 2} or (tag_lines and {line[1] for line in tag_lines} != allowed_refs):
            raise PublishBlocked("prepared translation remote tag identity is ambiguous")
        remote_tag = next((line[0] for line in tag_lines if line[1].endswith("^{}")), None)
        remote_tag_object = next((line[0] for line in tag_lines if not line[1].endswith("^{}")), None)
        if remote_main not in {base, target} or remote_tag not in {None, target} or remote_tag_object not in {None, local_tag_object}:
            raise PublishBlocked("prepared translation remote refs diverged")
        if entries and (remote_main != target or remote_tag != target):
            raise PublishBlocked("finalized translation remote refs differ")
        if not entries and remote_main == base and remote_tag is None:
            git(repo_root, release_git_plan(version)["push"], None)
        elif not entries and remote_main == target and remote_tag is None:
            git(repo_root, ["push", "origin", f"refs/tags/{tag}"], None)
        elif not entries and remote_main == base and remote_tag == target:
            git(repo_root, ["push", "origin", "HEAD:refs/heads/main"], None)
        if remote_main != target or remote_tag != target:
            git(repo_root, ["fetch", "origin", "main"], None)
            verified_main = git(repo_root, ["rev-parse", "origin/main"], None)
            verified_tags = git(repo_root, ["ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], None)
            verified_lines = verified_tags.splitlines()
            if verified_main != target or len(verified_lines) != 2 or set(verified_lines) != {f"{local_tag_object}\trefs/tags/{tag}", f"{target}\trefs/tags/{tag}^{{}}"}:
                raise PublishBlocked("prepared translation remote convergence was not verified")
        if not entries:
            if evidence_path.is_file():
                raise PublishBlocked("translation evidence exists before ledger finalization")
            ledger["translation_published_runs"].append(entry); _atomic_write_json(ledger_path, ledger)
        already_published = evidence_path.is_file()
        if already_published and _read_json(evidence_path) != evidence:
            raise PublishBlocked("prepared translation evidence differs")
        if not evidence_path.is_file():
            _atomic_write_json(evidence_path, evidence)
        if evidence_path.read_bytes() != json.dumps(evidence, ensure_ascii=False, indent=2).encode() + b"\n": raise PublishBlocked("prepared translation evidence write differs")
        _remove_prepared_control(state_root)
        return {**evidence, "status": "ALREADY_PUBLISHED"} if already_published else evidence

def _translation_finalization_records(repo_root: Path, git: GitRunner, control: dict[str, Any], candidate: dict[str, Any], replacement: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    run_id = str(control["run_id"]); article = candidate["articles"][0]
    changed = sorted(line for line in git(repo_root, ["diff", "--name-only", f"{control['base_sha']}..{control['target_commit_sha']}"], None).splitlines() if line)
    if not changed or any(not _publisher_owned_path(path) for path in changed):
        raise PublishBlocked("prepared translation commit diff differs")
    entry = {"run_id": run_id, "locale": article["locale"], "article_id": article["source_article_id"], "version": control["version"], "commit_sha": control["target_commit_sha"], "published_at": control["recorded_at"], "staging_receipt_sha256": control["stage_receipt_sha256"], "replaces_run_id": replacement["old_run_id"], "replaced_record_sha256": replacement["old_record_sha256"], "replacement_record_sha256": replacement["replacement_record_sha256"], "replacement_module_before_sha256": replacement["module_before_sha256"], "replacement_module_after_sha256": replacement["module_after_sha256"], "publication_plan_digest": control["publication_plan_digest"]}
    evidence = {"schema_version": SCHEMA_VERSION, "status": "PUBLISHED_TRANSLATION", "base_sha": control["base_sha"], "commit_sha": control["target_commit_sha"], "version": control["version"], "run_ids": [run_id], "locales": [entry["locale"]], "article_ids": [entry["article_id"]], "changed": changed, "public_article_count": _public_article_count(repo_root), "pushed": True, "reconciled": True}
    return entry, evidence
def _remove_prepared_control(state_root: Path) -> None:
    path = _unresolved_push_path(state_root); path.unlink()
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try: os.fsync(directory_fd)
    finally: os.close(directory_fd)

def _translation_prepared_context(
    published: list[tuple[str, str, str, str | None, dict[str, Any] | None]],
    run_ids: list[str], base_sha: str, version: str, state_root: Path, evidence_dir: Path,
) -> dict[str, Any] | None:
    staged = published[0][4] if len(published) == 1 else None
    replacement = staged.get("public_replacement") if isinstance(staged, dict) else None
    if replacement is None:
        return None
    digest = hashlib.sha256(pipeline.compact_json_bytes({"run_id": run_ids[0], "stage_receipt_sha256": staged["receipt_sha256"], "replacement": replacement, "base_sha": base_sha, "version": version, "target_tag": f"v{version}"})).hexdigest()
    return {"stage_receipt_sha256": staged["receipt_sha256"], **{key: staged[key] for key in ("approved_candidate_file_sha256", "approved_article_sha256", "approved_review_file_sha256", "formal_review_result_sha256", "formal_job_id", "formal_request_sha256")}, "replacement_of": replacement["old_run_id"], "replacement_reason": staged["terminal_owner"]["replacement_reason"], "record_before_sha256": replacement["old_record_sha256"], "record_after_sha256": replacement["replacement_record_sha256"], "module_before_sha256": replacement["module_before_sha256"], "module_after_sha256": replacement["module_after_sha256"], "manifest_sha256": replacement["manifest_sha256"], "base_sha": base_sha, "expected_remote_main_before": base_sha, "publication_plan_digest": digest, "ledger_path": str(_ledger_path(state_root)), "publish_evidence_path": str(evidence_dir / "translation-evidence.json"), "recorded_at": _now()}


def _owns_unresolved_push(state_root: Path, phase: str, journal: MutationJournal) -> bool:
    path = _unresolved_push_path(state_root)
    if not path.is_file() or journal.commit_sha is None:
        return False
    control = _read_json(path)
    return (
        control.get("phase") == phase
        and (control.get("candidate_sha") or control.get("target_commit_sha")) == journal.commit_sha
    )


def _clear_recovered_unpushed_batch_control(
    repo_root: Path, state_root: Path, git: GitRunner, control: dict[str, Any], phase: str,
) -> bool:
    """僅依已回退的真 Git／失敗收據，清除崩潰後殘留的多筆 push 控制紀錄。"""
    run_ids = control.get("run_ids")
    candidate_sha = control.get("candidate_sha")
    version = control.get("version")
    if (phase not in {"create", "rewrite"} or control.get("phase") != phase
        or control.get("status") != "PUSH_OUTCOME_UNKNOWN"
        or not isinstance(run_ids, list) or len(run_ids) <= 1
        or any(not isinstance(value, str) or not EXACT_RUN_ID_PATTERN.fullmatch(value) for value in run_ids)
        or len(set(run_ids)) != len(run_ids)
        or not isinstance(candidate_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", candidate_sha)
        or not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)):
        return False
    label = "publish" if phase == "create" else "rewrite"
    expected_evidence = state_root / "evidence" / f"{label}-{version}" / f"{label}-evidence.json"
    if Path(str(control.get("publish_evidence") or "")).resolve() != expected_evidence.resolve():
        return False
    matched: list[tuple[Path, dict[str, Any]]] = []
    for failure_path in (state_root / "evidence").glob(f"failed-{phase}-*/failure.json"):
        failure = _read_json(failure_path)
        if (failure.get("status") == "FAILED_RECOVERED" and failure.get("repo_recovered") is True
            and failure.get("phase") == phase and failure.get("run_ids") == run_ids
            and failure.get("failed_head") == candidate_sha
            and failure.get("status_after_recovery") == []
            and f"v{version}" in failure.get("removed_local_tags", [])):
            matched.append((failure_path, failure))
    if len(matched) != 1:
        return False
    failure_path, failure = matched[0]
    base_sha = failure.get("base_sha")
    if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise PublishBlocked("recovered batch base identity is invalid")
    for run_id in run_ids:
        retry_path = _retry_path(state_root, phase, run_id)
        if not retry_path.is_file():
            raise PublishBlocked("recovered batch retry evidence is incomplete")
        retry = _read_json(retry_path)
        if (retry.get("phase") != phase or retry.get("run_id") != run_id
            or Path(str(retry.get("evidence") or "")).resolve() != failure_path.resolve()
            or retry.get("candidate_preserved") is not True):
            raise PublishBlocked("recovered batch retry identity differs")
    ledger = _load_ledger(state_root)
    if any(
        item.get("run_id") in run_ids or item.get("version") == version or item.get("commit_sha") == candidate_sha
        for bucket in ("published_runs", "rewrite_released_runs", "translation_published_runs")
        for item in ledger[bucket]
    ):
        raise PublishBlocked("recovered batch already owns published ledger identity")
    git(repo_root, ["fetch", "origin", "main"], None)
    if (git(repo_root, ["rev-parse", "HEAD"], None) != base_sha
        or git(repo_root, ["rev-parse", "origin/main"], None) != base_sha
        or git(repo_root, ["rev-parse", f"{candidate_sha}^"], None) != base_sha
        or git(repo_root, ["status", "--porcelain"], None)
        or git(repo_root, ["tag", "--list", f"v{version}"], None)
        or git(repo_root, ["ls-remote", "origin", f"refs/tags/v{version}", f"refs/tags/v{version}^{{}}"], None)):
        raise PublishBlocked("recovered batch local or remote Git identity differs")
    control_path = _unresolved_push_path(state_root)
    if _read_json(control_path) != control:
        raise PublishBlocked("recovered batch control changed before cleanup")
    control_path.unlink()
    directory_fd = os.open(control_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return True


def _recoverable_publish(phase: str, count_key: str) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
    def decorate(function: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        @functools.wraps(function)
        def wrapped(
            repo_root: Path,
            queue_root: Path,
            state_root: Path,
            *args: Any,
            **kwargs: Any,
        ) -> dict[str, Any]:
            continuous_day = kwargs.pop("continuous_day", None)
            runtime = _validate_formal_runtime(repo_root, queue_root, state_root)
            git = kwargs.get("git", run_git)
            state_root.mkdir(parents=True, exist_ok=True)
            journal = MutationJournal(repo_root, git)
            with journal.state_scope(state_root) as admitted:
                if not admitted:
                    return {"schema_version": SCHEMA_VERSION, "status": "busy", count_key: 0}
                if os.environ.get("PANTHEON_FORMAL_RUNTIME") == "1" and (window := runtime.get("attended_capacity_window")):
                    formal_runtime.validate_attended_capacity_window(window, queue_root, state_root)
                control_path = _unresolved_push_path(state_root)
                if control_path.is_file():
                    control = _read_json(control_path)
                    if (phase in {"create", "rewrite"} and isinstance(control.get("run_ids"), list)
                        and len(control["run_ids"]) > 1):
                        journal.acquire_writer()
                        _clear_recovered_unpushed_batch_control(repo_root, state_root, git, control, phase)
                    selected = _normalize_exact_run_ids(kwargs.get("exact_run_ids"))
                    if phase == "translation" and control.get("status") == "PUSH_PREPARED" and selected == frozenset({str(control.get("run_id"))}):
                        return _resume_prepared_translation(repo_root, queue_root, state_root, git, control, _mutation_journal=journal)
                    _assert_no_unresolved_push(state_root)
                if continuous_day is not None and resolve_locale_policy(repo_root) is None:
                    count, _ = _continuous_daily_usage(queue_root, state_root, continuous_day)
                    if count >= CONTINUOUS_DAILY_MAX_ARTICLES:
                        return {
                            "schema_version": SCHEMA_VERSION,
                            "status": "daily_limit", "daily_articles": count,
                        }
                base_sha = _assert_clean_origin_head(repo_root, git)
                kwargs["_transaction_base_sha"] = base_sha
                kwargs["_mutation_journal"] = journal
                try:
                    _validate_formal_runtime(repo_root, queue_root, state_root)
                    result = function(repo_root, queue_root, state_root, *args, **kwargs)
                    journal.flush_deferred()
                    return result
                except PushOutcomeUnknown:
                    raise
                except PolicyRejected as error:
                    journal.acquire_writer()
                    if _owns_unresolved_push(state_root, phase, journal):
                        raise PushOutcomeUnknown("published handoff requires reconciliation; no rollback/retry") from error
                    if not journal.mutation_started:
                        raise
                    recovery_path = _recover_failed_publish(
                        repo_root,
                        state_root,
                        base_sha=base_sha,
                        phase=phase,
                        run_ids=journal.selected_run_ids,
                        error=error,
                        git=git,
                        journal=journal,
                    )
                    journal.flush_deferred()
                    recovery_run_ids = journal.recovery_run_ids(state_root, phase)
                    rejection_paths = _record_runtime_policy_rejections(
                        queue_root,
                        state_root,
                        phase,
                        recovery_run_ids,
                        error,
                    ) if recovery_run_ids else []
                    rejected_run_ids = [
                        str(_read_json(path)["run_id"])
                        for path in rejection_paths
                    ]
                    _record_retry_failure(
                        state_root,
                        phase,
                        rejected_run_ids,
                        error,
                        recovery_path,
                        retryable=False,
                    )
                    return {
                        "schema_version": SCHEMA_VERSION,
                        "status": "policy_rejected",
                        count_key: 0,
                        "base_sha": base_sha,
                        "policy_version": pipeline.publication_policy_version(),
                        "validator_result": "FAIL",
                        "failure_codes": sorted(
                            {
                                str(finding.get("code") or "unknown")
                                for finding in error.findings
                            }
                        ),
                        "retry_eligible": False,
                        "retry_status": "candidate_preserved_non_retryable",
                        "evidence": str(recovery_path),
                        "policy_rejection_evidence": [
                            str(path) for path in rejection_paths
                        ],
                    }
                except Exception as error:
                    journal.acquire_writer()
                    if _owns_unresolved_push(state_root, phase, journal) and not journal.prepush_control_write_failed:
                        raise PushOutcomeUnknown(
                            "push or published handoff requires reconciliation; no rollback/retry"
                        ) from error
                    if not journal.mutation_started:
                        raise
                    evidence_path = _recover_failed_publish(
                        repo_root,
                        state_root,
                        base_sha=base_sha,
                        phase=phase,
                        run_ids=journal.selected_run_ids,
                        error=error,
                        git=git,
                        journal=journal,
                    )
                    journal.flush_deferred()
                    _record_retry_failure(
                        state_root,
                        phase,
                        journal.recovery_run_ids(state_root, phase),
                        error,
                        evidence_path,
                    )
                    if journal.prepush_control_write_failed and control_path.is_file():
                        if not _owns_unresolved_push(state_root, phase, journal):
                            raise PublishBlocked("pre-push control identity differs after rollback")
                        try:
                            control_path.unlink()
                            directory_fd = os.open(control_path.parent, os.O_RDONLY)
                            try:
                                os.fsync(directory_fd)
                            finally:
                                os.close(directory_fd)
                        except Exception as cleanup_error:
                            raise PublishBlocked(
                                "pre-push control cleanup failed after rollback"
                            ) from cleanup_error
                    return {
                        "schema_version": SCHEMA_VERSION,
                        "status": "failed_recovered",
                        count_key: 0,
                        "base_sha": base_sha,
                        "error_type": type(error).__name__,
                        "evidence": str(evidence_path),
                        "retry_status": "candidate_preserved_deferred",
                    }

        return wrapped

    return decorate


def _run_files(queue_root: Path) -> list[Path]:
    runs_dir = queue_root / "runs"
    if not runs_dir.exists():
        return []
    return sorted(runs_dir.glob("*.json"), key=lambda path: path.name)


def _fresh_first_run_files(queue_root: Path, state_root: Path, phase: str) -> list[Path]:
    """未失敗候選優先；已有 retry 記錄者排到 fresh queue 之後。"""

    def priority(path: Path) -> tuple[bool, str, str]:
        try:
            state = _read_json(path)
            run_id = str(state.get("run_id") or "")
            registered_at = str(state.get("registered_at") or "")
        except (OSError, json.JSONDecodeError):
            run_id = ""
            registered_at = ""
        has_retry = bool(run_id and _retry_path(state_root, phase, run_id).is_file())
        if phase == "translation":
            return (has_retry, registered_at, path.name)
        return (has_retry, path.name, "")

    return sorted(_run_files(queue_root), key=priority)


def _selected_run_files(
    queue_root: Path,
    state_root: Path,
    phase: str,
    exact_run_ids: frozenset[str] | None,
) -> list[Path]:
    paths = _fresh_first_run_files(queue_root, state_root, phase)
    if exact_run_ids is None:
        return paths
    selected: list[Path] = []
    for path in paths:
        try:
            run_id = str(_read_json(path).get("run_id") or "")
        except (OSError, json.JSONDecodeError):
            continue
        if run_id in exact_run_ids:
            selected.append(path)
    return selected


def _ledger_path(state_root: Path) -> Path:
    return state_root / "ledger.json"


def _load_ledger(state_root: Path) -> dict[str, Any]:
    path = _ledger_path(state_root)
    if not path.exists():
        return {
            "schema_version": SCHEMA_VERSION,
            "published_runs": [],
            "quarantined_runs": [],
            "rewrite_released_runs": [],
            "superseded_runs": [],
            "translation_published_runs": [],
            "translation_deferred_runs": [],
        }
    ledger = _read_json(path)
    if ledger.get("schema_version") != SCHEMA_VERSION:
        raise PublishBlocked("publisher ledger schema is invalid")
    ledger.setdefault("published_runs", [])
    ledger.setdefault("quarantined_runs", [])
    ledger.setdefault("rewrite_released_runs", [])
    ledger.setdefault("superseded_runs", [])
    ledger.setdefault("translation_published_runs", [])
    ledger.setdefault("translation_deferred_runs", [])
    return ledger


def _continuous_daily_usage(
    queue_root: Path, state_root: Path, day: str,
) -> tuple[int, str | None]:
    """由既有已發布 ledger 與原候選重建篇數、最後成功線別。"""
    if date.fromisoformat(day).isoformat() != day:
        raise PublishBlocked("continuous publisher day is invalid")
    ledger = _load_ledger(state_root)
    records: list[tuple[datetime, tuple[int, ...], str, str, dict[str, Any]]] = []
    for bucket in ("published_runs", "rewrite_released_runs", "translation_published_runs"):
        for entry in ledger[bucket]:
            if not isinstance(entry, dict):
                raise PublishBlocked("continuous publisher ledger entry is invalid")
            try:
                stamped = datetime.fromisoformat(entry["published_at"])
                version = tuple(int(part) for part in entry["version"].split("."))
                run_id = entry["run_id"]
            except (KeyError, TypeError, ValueError) as error:
                raise PublishBlocked("continuous publisher ledger identity is incomplete") from error
            if stamped.tzinfo is None or not entry.get("commit_sha") or not run_id:
                raise PublishBlocked("continuous publisher ledger push identity is incomplete")
            records.append((stamped.astimezone(CONTINUOUS_TIMEZONE), version, run_id, bucket, entry))
    if not records:
        return 0, None
    recent = max(records, key=lambda item: (item[0], item[1]))
    today = [item for item in records if item[0].date().isoformat() == day]
    needed = {recent[2], *(item[2] for item in today)}
    paths: dict[str, Path] = {}
    for path in _run_files(queue_root):
        try:
            state = _read_json(path)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        run_id = state.get("run_id")
        if run_id in needed:
            if run_id in paths:
                raise PublishBlocked("continuous publisher run identity is duplicated")
            paths[run_id] = path
    if set(paths) != needed:
        raise PublishBlocked("continuous publisher published run source is missing")

    def source(run_id: str, bucket: str, entry: dict[str, Any]) -> tuple[str, int]:
        state = _read_json(paths[run_id])
        lane = state.get("lane")
        expected = {
            "published_runs": {"new"},
            "rewrite_released_runs": {"rewrite"},
            "translation_published_runs": {"i18n-new", "i18n-rewrite"},
        }[bucket]
        if lane not in expected:
            raise PublishBlocked("continuous publisher ledger lane differs from queue")
        run_dir = Path(str(state.get("run_dir") or ""))
        result = state.get("result") if isinstance(state.get("result"), dict) else {}
        candidate_path = Path(str(result.get("candidate") or run_dir / "candidate.json"))
        # 已發布舊稿仍沿登記身分讀取，不把新稿的 queue 位置回套歷史來源。
        if (
            state.get("run_id") != run_id
            or not run_dir.is_absolute()
            or run_dir.resolve() != run_dir
            or candidate_path != run_dir / "candidate.json"
            or candidate_path.resolve() != candidate_path
        ):
            raise PublishBlocked("continuous publisher candidate differs from registered run")
        candidate = _read_json(candidate_path)
        articles = candidate.get("articles")
        if candidate.get("run_id") != run_id or not isinstance(articles, list) or not articles:
            raise PublishBlocked("continuous publisher candidate article identity is incomplete")
        mode = {"new": "create", "rewrite": "rewrite_existing_body"}.get(lane, "translate_existing")
        if candidate.get("mode") != mode or any(not isinstance(article, dict) for article in articles):
            raise PublishBlocked("continuous publisher candidate mode differs from lane")
        if lane.startswith("i18n-") and len(articles) != 1:
            raise PublishBlocked("continuous publisher translation is not single article")
        if lane.startswith("i18n-"):
            article = articles[0]
            if (
                not entry.get("article_id")
                or article.get("source_article_id") != entry["article_id"]
                or article.get("locale") != entry.get("locale")
                or article.get("article_id") != f"{entry['article_id']}:{entry.get('locale')}"
            ):
                raise PublishBlocked("continuous publisher translation differs from ledger")
            identities = [entry["article_id"]]
        else:
            key = "id" if lane == "new" else "article_id"
            identities = [article.get(key) for article in articles]
            published_ids = entry.get("article_ids")
            if (
                any(type(value) is not str or not value for value in identities)
                or not isinstance(published_ids, list)
                or any(type(value) is not str or not value for value in published_ids)
                or len(set(published_ids)) != len(published_ids)
                or sorted(identities) != sorted(published_ids)
            ):
                raise PublishBlocked("continuous publisher candidate differs from ledger")
        identity = state.get("identity_envelope")
        if identity is not None and (
            not isinstance(identity, dict)
            or identity.get("lane") != lane
            or identity.get("mode") != mode
            or identity.get("article_ids") != sorted(identities)
        ):
            raise PublishBlocked("continuous publisher registered identity differs from candidate")
        return lane, len(articles)

    last_lane, _ = source(recent[2], recent[3], recent[4])
    count = sum(source(run_id, bucket, entry)[1] for _, _, run_id, bucket, entry in today)
    return count, last_lane


LOCALE_POLICY_PATH = Path("config/agy_content_locale_policy.json")
LOCALE_POLICY_ENV = "PANTHEON_CONTENT_LOCALE_POLICY_FILE"
DAILY_TOTAL_OVERRIDE_NAME = "daily-article-total.json"
_DAILY_TOTAL_OVERRIDES: dict[Path, int | None] = {}


def _runtime_daily_total(actor: Path) -> int | None:
    """讀正式環境的每日上線篇數調整檔；沒有檔案時沿用版本內設定。

    同一行程只讀一次，避免一輪作業中途改數字造成前後不一致；服務每分鐘重啟，下一輪即生效。
    """
    root = os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT")
    if (os.environ.get("PANTHEON_FORMAL_RUNTIME") != "1" or not root
            or Path(os.environ.get("PANTHEON_RUNTIME_ACTOR_ROOT") or "/").resolve() != actor):
        return None
    file = Path(root) / DAILY_TOTAL_OVERRIDE_NAME
    if file not in _DAILY_TOTAL_OVERRIDES:
        total = None
        if file.is_symlink() or file.exists():
            try:
                value = None if file.is_symlink() else _read_json(file)
            except (OSError, ValueError) as error:
                raise PublishBlocked("daily total override is unreadable") from error
            total = value.get("daily_total") if isinstance(value, dict) and set(value) == {"daily_total"} else None
            if type(total) is not int or not 0 <= total <= CONTINUOUS_DAILY_MAX_ARTICLES:
                raise PublishBlocked("daily total override is invalid")
        _DAILY_TOTAL_OVERRIDES[file] = total
    return _DAILY_TOTAL_OVERRIDES[file]


def resolve_locale_policy(
    repo_root: Path, *, daily_total: int | None = None,
    enabled_locales: Iterable[str] | None = None, path: Path | None = None,
) -> dict[str, Any] | None:
    """兩個服務及所有入口共讀同一actor配置；未啟用時完整保留舊caller。"""
    selected = path or os.environ.get(LOCALE_POLICY_ENV)
    authority = _TRANSACTION_RUNTIME_AUTHORITY.get()
    actor = authority[0] if authority is not None and repo_root.resolve() == authority[1] else repo_root.resolve()
    if not selected and (actor / LOCALE_POLICY_PATH).exists():
        selected = actor / LOCALE_POLICY_PATH
    explicit = daily_total is not None or enabled_locales is not None
    value = None
    if selected:
        file = Path(selected)
        if not file.is_absolute():
            file = actor / file
        try:
            if file.is_symlink() or file.resolve(strict=True) != actor / LOCALE_POLICY_PATH:
                raise ValueError("locale policy must use the actor's single configuration file")
            value = _read_json(file)
        except (OSError, ValueError) as error:
            raise PublishBlocked("locale policy is missing or not the shared actor configuration") from error
        if not isinstance(value, dict) or set(value) != {"enabled", "daily_total", "enabled_locales"}:
            raise PublishBlocked("locale policy fields are invalid")
        enabled = value.pop("enabled")
        if type(enabled) is not bool:
            raise PublishBlocked("locale policy enabled must be boolean")
        if not enabled:
            value = None
        elif (override := _runtime_daily_total(actor)) is not None:
            value["daily_total"] = override
    if explicit:
        if daily_total is None or enabled_locales is None:
            raise PublishBlocked("locale quota requires explicit total and enabled locales")
        requested = {"daily_total": daily_total, "enabled_locales": list(enabled_locales)}
        if value is not None and requested != value:
            raise PublishBlocked("locale quota caller differs from shared configuration")
        value = requested
    if value is None:
        return None
    total, locales = value["daily_total"], value["enabled_locales"]
    if (type(total) is not int or total < 0 or not isinstance(locales, list)
            or any(type(l) is not str or l not in MATRIX_LOCALES for l in locales)
            or len(locales) != len(set(locales))):
        raise PublishBlocked("locale policy values are invalid")
    return {"daily_total": total, "enabled_locales": tuple(locales)}


@contextmanager
def prepared_state_scope(
    journal: MutationJournal, queue_root: Path, state_root: Path, *, blocking: bool | None = None,
) -> Iterator[bool]:
    """先在鎖外讀完歷史保全再取鎖；搶不到回 False，守門員要停線則上拋 RuntimeWorkBusy。

    blocking=False 維持立即讓路：鎖正忙時連歷史保全都不讀。
    預設為有界等待：讀歷史與等鎖合計不超過 STATE_LOCK_WAIT_SECONDS，且整個行程共用，
    因為期間都持有 runtime-work.lock 的 SH，會延後守門員停線（逾時 30 秒）。
    """
    if not journal._scope_active:
        from scripts import pantheon_content_release_preservation as preservation
        if blocking is False:
            with journal.state_scope(state_root, blocking=False) as free:
                pass
            if not free:
                yield False
                return
        started = time.monotonic()
        try:
            preservation.prepare_history(queue_root, state_root, _capacity_stop_check())
        finally:
            if blocking is None:
                _state_lock_wait_spend(time.monotonic() - started)
    wait = max(0.0, STATE_LOCK_WAIT_SECONDS - _STATE_LOCK_WAIT_SPENT) if blocking is None else blocking
    with journal.state_scope(state_root, blocking=wait) as admitted:
        yield admitted


def locale_dispatch_holds(
    repo_root: Path, queue_root: Path, state_root: Path, states: Iterable[dict[str, Any]],
    *, publisher_journal: MutationJournal | None = None, blocking: bool | None = False,
) -> dict[str, str]:
    """單一非mutation准入階段共用quota；跨日／跨呼叫重讀，不保留快取。"""
    selected = list(states)
    policy = resolve_locale_policy(repo_root)
    if policy is None or not selected:
        return {}
    journal = publisher_journal or MutationJournal(repo_root, run_git)
    holds: dict[str, str] = {}
    with prepared_state_scope(journal, queue_root, state_root, blocking=blocking) as admitted:
        if not admitted:
            return {state["run_id"]: "publisher busy; retain queued work" for state in selected}
        journal._acquire_state(blocking=False)
        usage = None
        for state in selected:
            day = datetime.now(CONTINUOUS_TIMEZONE).date().isoformat()
            if usage is None or usage["day"] != day:
                usage = locale_daily_quota_usage(repo_root, queue_root, state_root, day, **policy)
            try:
                identity = state.get("identity_envelope") or {}
                mode = identity.get("mode")
                brief = _read_json(Path(state["run_dir"]) / "brief.json")
                binding = state.get("create_input")
                targets = ({a["locale"] for a in brief["articles"]} if mode == "translate_existing" else
                           {binding["source"]["locale"] if binding else "zh-TW"})
                for locale in targets:
                    if locale not in policy["enabled_locales"]:
                        raise LocaleQuotaFull("locale_disabled")
                    if mode == "create" and usage["legacy_in_flight"][locale]:
                        raise LocaleQuotaFull("legacy_drain")
                if mode == "create" and state["run_id"] not in usage["eligible_run_ids"]:
                    raise LocaleQuotaFull("legacy_topic_completed_or_held")
                if state["run_id"] not in usage["dispatch_run_ids"]:
                    raise LocaleQuotaFull("daily_limit; retain excess admitted work for later")
            except LocaleQuotaFull as error:
                holds[state["run_id"]] = str(error)
    return holds


def assert_locale_dispatch(
    repo_root: Path, queue_root: Path, state_root: Path, state: dict[str, Any],
    *, publisher_journal: MutationJournal | None = None,
) -> None:
    """原單筆送模入口保持每次重讀，不claim、不失敗、不重派。"""
    try:
        holds = locale_dispatch_holds(repo_root, queue_root, state_root, [state], publisher_journal=publisher_journal,
                                      blocking=None if _DISPATCH_MAY_WAIT.get() else False)
    except formal_runtime.RuntimeWorkBusy as error:
        raise CapacityStopHold("capacity stop pending; retain queued work") from error
    if holds:
        raise LocaleQuotaFull(holds[state["run_id"]])


def locale_daily_quota_usage(
    repo_root: Path, queue_root: Path, state_root: Path, day: str, *,
    daily_total: int, enabled_locales: Iterable[str],
    publisher_journal: MutationJournal | None = None,
    _inventory_by_locale: dict[str, list[dict[str, Any]] | Exception] | None = None,
    _inventory_commit: str | None = None,
) -> dict[str, Any]:
    """原queue保留所有權；日額只計已驗身分且目前可寫的在途槽，不另建帳。"""
    if _inventory_by_locale is not None and (publisher_journal is None
            or not publisher_journal._scope_active or publisher_journal._locks is None
            or publisher_journal.repo_root.resolve() != repo_root.resolve()
            or publisher_journal._state_root is None
            or publisher_journal._state_root.resolve() != state_root.resolve()):
        raise PublishBlocked("quota inventory reuse requires original publisher lock scope")
    if _inventory_commit is not None:
        if _inventory_by_locale is None:
            raise PublishBlocked("quota prepared inventory is missing")
        if pipeline._locale_matrix_git(repo_root, "rev-parse", "refs/remotes/origin/main^{commit}").strip() != _inventory_commit:
            raise PublishBlocked("quota prepared inventory source changed")
    from scripts import agy_gemini_coordinator as coordinator, pantheon_content_release_preservation as preservation

    known = MATRIX_LOCALES
    locales = tuple(enabled_locales)
    if (type(daily_total) is not int or daily_total < 0
            or len(set(locales)) != len(locales) or any(locale not in known for locale in locales)):
        raise PublishBlocked("locale quota configuration is invalid")
    global_published, _ = _continuous_daily_usage(queue_root, state_root, day)
    ledger = _load_ledger(state_root)
    states = {}
    state_paths = {}
    for path in _run_files(queue_root):
        if path.is_symlink():
            raise PublishBlocked("locale quota registry is not canonical")
        state = _read_json(path)
        if not isinstance(state, dict) or type(state.get("run_id")) is not str:
            raise PublishBlocked("locale quota registry identity is invalid")
        if state["run_id"] in states:
            raise PublishBlocked("locale quota registry identity is duplicated")
        states[state["run_id"]] = state
        state_paths[state["run_id"]] = path
    published = {locale: 0 for locale in known}
    last_activity = {locale: 0.0 for locale in known}
    retry_attempts = {locale: 0 for locale in known}
    finished = set()
    for bucket in ("published_runs", "rewrite_released_runs", "translation_published_runs"):
        for entry in ledger[bucket]:
            run_id = entry["run_id"]
            finished.add(run_id)
            if datetime.fromisoformat(entry["published_at"]).astimezone(CONTINUOUS_TIMEZONE).date().isoformat() != day:
                continue
            state = states[run_id]
            candidate = _read_json(Path(state["run_dir"]) / "candidate.json")
            binding = state.get("create_input")
            pinned_locale = binding["source"]["locale"] if isinstance(binding, dict) else None
            for article in candidate["articles"]:
                locale = article.get("locale", "zh-TW")
                if locale not in known or (pinned_locale is not None and locale != pinned_locale):
                    raise PublishBlocked("locale quota published identity differs from first binding")
                published[locale] += 1
                last_activity[locale] = max(last_activity[locale], datetime.fromisoformat(entry["published_at"]).timestamp())
    if sum(published.values()) != global_published:
        raise PublishBlocked("locale quota differs from global published facts")
    jobs = set()
    for queue in [queue_root, *sorted((queue_root / "lanes").glob("*"))]:
        for kind in ("approved", "outbox", "processing"):
            for path in (queue / kind).glob("*.json"):
                if path.is_symlink():
                    raise PublishBlocked("locale quota job is not canonical")
                request = _read_json(path)
                if not isinstance(request, dict) or type(request.get("namespace")) is not str:
                    raise PublishBlocked("locale quota job namespace is unknown")
                jobs.add(request["namespace"])
    pending = {locale: set() for locale in known}
    owned_pending = {locale: set() for locale in known}
    eligible_run_ids = set()
    legacy = {locale: set() for locale in known}
    held_legacy = {str(e.get("run_id")) for key in ("translation_deferred_runs", "quarantined_runs", "superseded_runs") for e in ledger[key]}
    rejected = {str(e.get("run_id")) for e in ledger["quarantined_runs"]}
    owner_facts, _ = _locale_named_owner_facts(queue_root, state_root, ledger=ledger)
    history_context: dict[str, Any] = {"known_namespaces": {f["namespace"] for f in owner_facts
        if f["valid"] and f["kind"] != "pending_seed"}}
    history_context["proof_context"] = preservation.history_proof_context(repo_root, queue_root, state_root)
    # 僅本次 quota 投影共用 metadata；每筆 run 的原件與 eligibility 仍逐一驗證。
    inventory_by_locale = _inventory_by_locale if _inventory_by_locale is not None else {}
    for run_id, state in states.items():
        if run_id in finished:
            continue
        identity = state.get("identity_envelope")
        # 未activate的run-ID保留尚不可dispatch；必須在activate的共同鎖內重新准入。
        if state.get("status") == "reserved" and identity is None:
            continue
        try:
            if coordinator._verified_closed_run_history(queue_root,
                    state_paths[run_id], state, history_context):
                continue
        except ValueError as error:
            raise PublishBlocked(str(error)) from error
        if not isinstance(identity, dict):
            raise PublishBlocked("locale quota pending identity is unknown")
        try:
            coordinator._validate_identity_envelope(identity)
            run_dir = Path(state["run_dir"])
            if not run_dir.is_absolute() or run_dir.resolve() != run_dir:
                raise ValueError("run directory is not canonical")
            brief = _read_json(run_dir / "brief.json")
            if (coordinator._identity_envelope_from_brief(brief) != identity
                    or (state.get("mode"), state.get("lane")) != (identity["mode"], identity["lane"])
                    or brief.get("run_id") != run_id):
                raise ValueError("run identity differs")
            if state.get("status") not in {"active", "complete", "failed"}:
                raise ValueError("run status is unknown")
            binding = pipeline.validate_registered_create_input(state, brief, repo_root=repo_root)
            # 原envelope、routing、brief與首次create綁定都同意後才可排除非native。
            if identity["mode"] in {"translate_existing", "rewrite_existing_body"}:
                targets = ({a["locale"] for a in brief["articles"]} if identity["mode"] == "translate_existing" else {"zh-TW"})
                if not targets <= set(known):
                    raise ValueError("legacy drain locale is unknown")
                if state["status"] in {"active", "complete"} and run_id not in held_legacy:
                    for target in targets:
                        legacy[target].add(run_id)
                continue
            locale = binding["source"]["locale"] if binding is not None else "zh-TW"
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise PublishBlocked("locale quota pending identity is unknown") from error
        if locale not in known or state.get("status") not in {"active", "complete", "failed"}:
            raise PublishBlocked("locale quota pending state is unknown")
        retry = _retry_path(state_root, "create", run_id)
        if retry.is_file() and not retry.is_symlink():
            try:
                hint = _read_json(retry)
                stamped = datetime.fromisoformat(hint["last_attempt_at"])
                if stamped.tzinfo is not None and type(hint.get("attempts")) is int and hint["attempts"] >= 0:
                    last_activity[locale] = max(last_activity[locale], stamped.timestamp())
                    retry_attempts[locale] += hint["attempts"]
            except (OSError, ValueError, KeyError, TypeError):
                pass  # 排序線索非准入證據；原retry eligibility仍會拒絕壞資料。
        if state["status"] == "failed":
            residual = (state.get("last_job_id") or state.get("result") or state.get("failed_external_job_replacement")
                        or state.get("error_code") or hashlib.sha256(run_id.encode()).hexdigest()[:24] in jobs
                        or any(path.name not in {"brief.json", "public-brief.json", ".approved-stage.lock"}
                               for path in run_dir.iterdir()))
            if not residual:
                continue
        owned_pending[locale].update(identity["article_ids"])
        if locale not in locales:
            continue
        # 日額只算真正上線的文章；退稿與失敗只留紀錄，不占名額（題目所有權仍保留在 owned）。
        # 重開後離開退稿帳或改回 active 即重新占位；每日呼叫總量另由 provider admission cap 限制。
        if state["status"] == "failed" or (state["status"] == "complete" and run_id in rejected):
            continue
        # 先驗完原件／首次綁定才判已知不可寫；舊無pin工作與redraft保留原占位。
        if binding is not None and not state.get("create_redraft"):
            row_ids = {a.get("matrix", {}).get("id", a.get("target", {}).get("id")) for a in brief["articles"]}
            if _inventory_commit is not None:
                if locale not in inventory_by_locale:
                    raise PublishBlocked("quota prepared inventory locale is missing")
                if isinstance(inventory_by_locale[locale], Exception):
                    raise inventory_by_locale[locale]
            if not pipeline.locale_topic_available(repo_root, locale, row_ids,
                    inventory_by_locale=inventory_by_locale):
                continue
        pending[locale].update(identity["article_ids"])
        eligible_run_ids.add(run_id)
    usage = {"day": day, "daily_total": daily_total,
            "per_locale_limit": daily_total // len(locales) if locales else 0,
            "enabled_locales": list(locales), "global_published": global_published,
            "legacy_in_flight": {l: sorted(ids) for l, ids in legacy.items()},
            "published": published, "in_flight": {locale: sorted(ids) for locale, ids in pending.items()},
            "owned_in_flight": {locale: sorted(ids) for locale, ids in owned_pending.items()},
            "eligible_run_ids": sorted(eligible_run_ids),
            "last_activity": last_activity, "retry_attempts": retry_attempts}
    remaining = {l: max(0, usage["per_locale_limit"] - usage["published"][l]) for l in locales}
    global_remaining = max(0, daily_total - usage["global_published"])
    allowed: set[str] = set()
    for current in sorted(states.values(), key=lambda item: (str(item.get("registered_at") or ""), item["run_id"])):
        current_identity = current.get("identity_envelope") or {}
        current_mode = current_identity.get("mode")
        if current_mode == "create":
            ref = current.get("create_input")
            lang = ref["source"]["locale"] if ref else "zh-TW"
            ids = current_identity.get("article_ids", [])
            if (lang not in remaining or not ids or usage["legacy_in_flight"][lang]
                    or current["run_id"] not in usage["eligible_run_ids"]):
                continue
            counts = {lang: len(ids)}
        elif current_mode in {"translate_existing", "rewrite_existing_body"}:
            if not any(current["run_id"] in ids for ids in usage["legacy_in_flight"].values()):
                continue
            old = _read_json(Path(current["run_dir"]) / "brief.json")
            counts: dict[str, int] = {}
            for article in old["articles"]:
                lang = article.get("locale", "zh-TW")
                counts[lang] = counts.get(lang, 0) + 1
            if any(l not in remaining or current["run_id"] not in usage["legacy_in_flight"][l] for l in counts):
                continue
        else:
            continue
        weight = sum(counts.values())
        if weight <= global_remaining and all(n <= remaining[l] for l, n in counts.items()):
            allowed.add(current["run_id"])
            global_remaining -= weight
            for l, n in counts.items():
                remaining[l] -= n
    usage["dispatch_run_ids"] = sorted(allowed)
    try:
        coordinator._assert_closed_history_unchanged(history_context)
    except ValueError as error:
        raise PublishBlocked(str(error)) from error
    return usage


def assert_locale_quota(
    journal: MutationJournal, queue_root: Path, state_root: Path,
    article_slots: Iterable[tuple[str, str]], *, daily_total: int,
    enabled_locales: Iterable[str], publishing: bool = False, day: str | None = None, existing_release: bool = False,
) -> dict[str, Any]:
    """原共同鎖內驗准入或發布；發布把自己的占位轉已發，不能再加一次占位。"""
    if (not journal._scope_active or journal._locks is None or journal._state_root is None
            or journal._state_root.resolve() != state_root.resolve()):
        raise PublishBlocked("locale quota requires the original publisher lock scope")
    slots = list(article_slots)
    if (not slots or len(set(slots)) != len(slots)
            or any(type(id) is not str or not id.strip() for _, id in slots)):
        raise PublishBlocked("locale quota article slots are invalid")
    usage = locale_daily_quota_usage(journal.repo_root, queue_root, state_root,
        day or datetime.now(CONTINUOUS_TIMEZONE).date().isoformat(), daily_total=daily_total,
        enabled_locales=enabled_locales)
    requested = {locale: [] for locale in usage["enabled_locales"]}
    for locale, id in slots:
        if locale not in MATRIX_LOCALES:
            raise PublishBlocked("locale quota article locale is unknown")
        if locale not in requested:
            raise LocaleQuotaFull("locale_disabled")
        requested[locale].append(id)
    occupied = 0 if publishing else sum(
        min(len(usage["in_flight"][locale]), max(0, usage["per_locale_limit"] - usage["published"][locale]))
        for locale in requested)
    if usage["global_published"] + occupied + len(slots) > daily_total:
        raise LocaleQuotaFull("global daily quota limit reached")
    for locale, ids in requested.items():
        if not ids:
            continue
        pending = set(usage["in_flight"][locale])
        if not publishing and usage["legacy_in_flight"][locale]:
            raise LocaleQuotaFull("legacy_drain")
        if publishing and not existing_release:
            if not set(ids) <= set(usage["owned_in_flight"][locale]):
                raise PublishBlocked("publication lacks a registered locale quota slot")
            # 原Guard已開始套用本次候選後，DOM不是已發布事實；仍驗原登記所有權及實際日量。
            if not journal.mutation_started and not set(ids) <= pending:
                raise LocaleQuotaFull("legacy_topic_completed_or_held")
        if usage["published"][locale] + (0 if publishing else len(pending)) + len(ids) > usage["per_locale_limit"]:
            raise LocaleQuotaFull("locale daily quota limit reached")
    return usage


def _ledger_article_ids(entry: object, label: str) -> list[str]:
    if not isinstance(entry, dict):
        raise PublishBlocked(f"{label} ledger identity mismatch")
    article_ids = entry.get("article_ids")
    if (
        not isinstance(article_ids, list)
        or any(
            type(article_id) is not str
            or not article_id
            or article_id.strip() != article_id
            for article_id in article_ids
        )
        or article_ids != sorted(set(article_ids))
    ):
        raise PublishBlocked(f"{label} ledger identity mismatch")
    return list(article_ids)


def _ledger_run_lifecycle(
    ledger: dict[str, Any],
    *,
    run_id: str,
    article_ids: list[str],
) -> str | None:
    matched: list[tuple[str, str]] = []
    for key, lifecycle in (
        ("published_runs", "published"),
        ("superseded_runs", "superseded"),
    ):
        entries = ledger.get(key)
        if not isinstance(entries, list):
            raise PublishBlocked("publisher ledger schema is invalid")
        seen = 0
        for entry in entries:
            if not isinstance(entry, dict):
                raise PublishBlocked("publisher ledger schema is invalid")
            if entry.get("run_id") != run_id:
                continue
            seen += 1
            if _ledger_article_ids(entry, lifecycle) != article_ids:
                raise PublishBlocked(f"{lifecycle} ledger identity mismatch")
            matched.append((key, lifecycle))
        if seen > 1:
            raise PublishBlocked(f"{lifecycle} ledger identity mismatch")
    if len(matched) > 1:
        raise PublishBlocked("publisher ledger lifecycle conflict")
    return matched[0][1] if matched else None


def _record_translation_deferred(state_root: Path, run_id: str, reason: str) -> None:
    ledger = _load_ledger(state_root)
    existing = {(str(item.get("run_id")), str(item.get("reason"))) for item in ledger["translation_deferred_runs"]}
    if run_id and (run_id, reason) not in existing:
        ledger["translation_deferred_runs"].append({"run_id": run_id, "reason": reason, "recorded_at": _now()})
        _atomic_write_json(_ledger_path(state_root), ledger)


def _record_quarantine(state_root: Path, state: dict[str, Any], reason: str) -> None:
    ledger = _load_ledger(state_root)
    existing = {(str(item.get("run_id")), str(item.get("reason"))) for item in ledger["quarantined_runs"]}
    run_id = str(state.get("run_id") or "")
    if run_id and (run_id, reason) not in existing:
        ledger["quarantined_runs"].append({"run_id": run_id, "reason": reason, "recorded_at": _now()})
        _write_json(_ledger_path(state_root), ledger)


def _rewrite_quarantined_run_ids(ledger: dict[str, Any]) -> set[str]:
    return {
        str(item.get("run_id"))
        for item in ledger["quarantined_runs"]
        if str(item.get("reason")) != "publisher only supports create mode"
    }


def _load_completed_run(state_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    state = _read_json(state_path)
    if state.get("schema_version") != SCHEMA_VERSION or state.get("status") != "complete":
        raise PublishBlocked("run state is not complete")
    run_dir = Path(str(state.get("run_dir") or ""))
    result = state.get("result") if isinstance(state.get("result"), dict) else {}
    candidate_path = Path(str(result.get("candidate") or run_dir / "candidate.json"))
    review_path = run_dir / "review.json"
    if not candidate_path.is_file() or not review_path.is_file():
        raise PublishBlocked("candidate or review json is missing")
    candidate = _read_json(candidate_path)
    review = _read_json(review_path)
    if candidate.get("run_id") != state.get("run_id") or review.get("run_id") != state.get("run_id"):
        raise PublishBlocked("run id drift between state, candidate, and review")
    try:
        if candidate.get("mode") == "translate_existing":
            brief = multilingual.read_translation_brief_payload(run_dir / "brief.json")
            multilingual.validate_translation_candidate(brief, candidate)
        else:
            pipeline.validate_candidate(candidate)
        pipeline.validate_review(review, candidate["articles"])
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise PublishBlocked(f"run payload validation failed: {type(error).__name__}") from error
    return state, candidate, review




def _locale_published_slot_metadata(repo_root: Path) -> list[dict[str, Any]]:
    """只投影既有原文／語系 record 身分與 URL，不載入正文 graph 或 C1 cache。"""
    script = """
import { getArticlePath, listArticleRecords } from './app/web/static/article-registry.js';
import { listArticleLocaleRecords, localizedArticlePath } from './app/web/static/article-locales.js';
const originals = listArticleRecords().map(r => ({article_id: r.id, locale: 'zh-TW', url: getArticlePath(r)}));
const paths = new Map(originals.map(r => [r.article_id, r.url]));
const localized = listArticleLocaleRecords().map(r => ({article_id: r.articleId, locale: r.locale,
  url: r.origin === 'native' ? r.canonicalPath : localizedArticlePath(r.sourcePath, r.locale),
  origin: r.origin || 'translation', source_path: r.sourcePath,
  original_path: paths.get(r.articleId) || null}));
console.log(JSON.stringify([...originals, ...localized]));
"""
    try:
        rows = json.loads(pipeline._run_registry_node_script(repo_root, script).stdout)
        if not isinstance(rows, list):
            raise ValueError("published metadata must be a list")
        return rows
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise PublishBlocked("locale slot published metadata is unknown") from error


def _locale_named_owner_facts(
    queue_root: Path, state_root: Path | None, *, ledger: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """搬移原slot的pending／ledger具名判讀；只回傳本次記憶體facts。"""
    facts: list[dict[str, Any]] = []
    def fact(kind: str, ids: list[str], locale: str | None, run_id: str, valid: bool = True) -> None:
        facts.append({"kind": kind, "ids": ids, "locale": locale, "run_id": run_id, "valid": valid,
                      "namespace": hashlib.sha256(run_id.encode()).hexdigest()[:24] if isinstance(run_id, str) else None})
    for path in sorted((queue_root / "translation-pending-dependencies").glob("*.json")):
        try:
            if path.is_symlink():
                raise ValueError("symlink")
            row = _read_json(path)
            if not isinstance(row, dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as error:
            raise PublishBlocked(f"locale slot identity is unknown: {path}") from error
        ids, locale, run_id = [row.get("source_article_id")], row.get("locale"), row.get("run_id")
        valid = (isinstance(ids[0], str) and bool(ids[0]) and isinstance(run_id, str) and bool(run_id)
                 and locale in multilingual.TRANSLATION_LOCALES
                 and row.get("payload_digest") == pipeline.article_sha256({k: v for k, v in row.items() if k != "payload_digest"}))
        fact("pending_dependency", ids, locale, run_id, valid)
    if ledger is None:
        ledger = _load_ledger(state_root) if state_root is not None else {}
    for bucket in ("published_runs", "rewrite_released_runs"):
        for row in ledger.get(bucket, []):
            ids, run_id = row.get("article_ids"), row.get("run_id")
            if (not isinstance(ids, list) or not ids or any(not isinstance(value, str) or not value for value in ids)
                    or not isinstance(run_id, str)):
                raise PublishBlocked("locale slot ledger article identity is unknown")
            binding = row.get("create_input")
            locale = (binding.get("source") or {}).get("locale") if isinstance(binding, dict) else "zh-TW"
            if bucket == "published_runs":
                for source_id in ids:
                    fact("published_ledger", [source_id], locale, run_id)
            for source_id in ids:
                for seed_locale in multilingual.TRANSLATION_LOCALES:
                    translation_id = multilingual.translation_run_id(run_id, source_id, seed_locale)
                    if translation_id in row.get("translation_run_ids", []):
                        fact("seeded_translation", [source_id], seed_locale, translation_id)
            if row.get("translation_seed_status") == "pending" or row.get("translation_seed_errors"):
                for source_id in ids:
                    for seed_locale in multilingual.TRANSLATION_LOCALES:
                        fact("pending_seed", [source_id], seed_locale, run_id)
    return facts, ledger


def locale_slot_owners(
    repo_root: Path, queue_root: Path, state_root: Path, article_id: str, locale: str, *,
    exclude_run_ids: frozenset[str] = frozenset(), target: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """只由既有 facts 衍生占位；未知依已具名身分限域，不保存第二份索引。"""
    if not article_id or locale not in MATRIX_LOCALES:
        raise PublishBlocked("locale slot identity is unknown")
    target_url = (("" if locale == "zh-TW" else f"/{locale}") + _article_path(target)) if target else None
    from scripts import agy_gemini_coordinator as coordinator, pantheon_content_release_preservation as preservation

    history_context: dict[str, Any] = {"proof_context": preservation.history_proof_context(repo_root, queue_root, state_root)}
    owners: list[dict[str, Any]] = []
    named: list[dict[str, Any]] = []

    def read(path: Path) -> dict[str, Any]:
        try:
            if path.is_symlink():
                raise ValueError("symlink")
            value = _read_json(path)
            if not isinstance(value, dict):
                raise ValueError("not an object")
            return value
        except (OSError, ValueError) as error:
            raise PublishBlocked(f"locale slot identity is unknown: {path}") from error

    def unrelated(ids: list[str], fact_locale: str | None, url: str | None = None) -> bool:
        if fact_locale in MATRIX_LOCALES and fact_locale != locale:
            return True
        return article_id not in ids and (target_url is None or (url is not None and url != target_url))

    def add(kind: str, ids: list[str], fact_locale: str | None, run_id: str | None, url: str | None = None) -> None:
        if run_id in exclude_run_ids or unrelated(ids, fact_locale, url):
            return
        if fact_locale not in MATRIX_LOCALES:
            raise PublishBlocked("locale slot related owner locale is unknown")
        if article_id in ids or (target_url is not None and url == target_url):
            owners.append({"kind": kind, "run_id": run_id, "article_ids": ids, "locale": fact_locale, "url": url})
        elif target_url is not None:
            raise PublishBlocked("locale slot related owner URL is unknown")

    published = _locale_published_slot_metadata(repo_root)
    if target_url is None:
        # 翻譯沿已發布原文 URL；不同文章 ID 仍共用同一 locale URL namespace。
        original_urls = [row.get("url") for row in published if isinstance(row, dict)
                         and row.get("locale") == "zh-TW" and row.get("article_id") == article_id]
        if original_urls:
            if (any(not isinstance(url, str) or not url.startswith("/") for url in original_urls)
                    or len(set(original_urls)) != 1):
                raise PublishBlocked("locale slot related original URL is unknown")
            target_url = ("" if locale == "zh-TW" else f"/{locale}") + original_urls[0]
    for row in published:
        if not isinstance(row, dict):
            raise PublishBlocked("locale slot published identity is unknown")
        ids = [row.get("article_id")]
        if unrelated(ids, row.get("locale"), row.get("url")):
            continue
        if (not ids[0] or not row.get("url")
                or (row.get("origin") != "native" and row.get("locale") != "zh-TW" and row.get("source_path") != row.get("original_path"))):
            raise PublishBlocked("locale slot related published identity is unknown")
        add("published_native" if row.get("origin") == "native" else "published", ids, row.get("locale"), None, row.get("url"))

    def source_url(ids: list[str], fact_locale: str | None) -> str | None:
        paths = {row["url"] for row in published if row.get("locale") == "zh-TW" and row.get("article_id") in ids}
        if len(paths) == 1 and fact_locale in MATRIX_LOCALES:
            return ("" if fact_locale == "zh-TW" else f"/{fact_locale}") + paths.pop()
        return None

    def published_url(source_id: str, fact_locale: str | None) -> str | None:
        # Native沒有中文來源；沿本次既有metadata逐篇核同(locale,id)的canonical。
        if fact_locale in NATIVE_LOCALES:
            matches = [row for row in published if row.get("article_id") == source_id and row.get("locale") == fact_locale]
            if (len(matches) != 1 or matches[0].get("origin") != "native"
                    or not isinstance(matches[0].get("url"), str)
                    or not matches[0]["url"].startswith(f"/{fact_locale}/")):
                return None
            return matches[0]["url"]
        return source_url([source_id], fact_locale)

    def remember(ids: list[str], fact_locale: str | None, run_id: str, url: str | None = None) -> None:
        named.append({"ids": ids, "locale": fact_locale, "run_id": run_id,
                      "namespace": hashlib.sha256(run_id.encode()).hexdigest()[:24], "url": url})

    owner_facts, ledger = _locale_named_owner_facts(queue_root, state_root)
    for item in owner_facts:
        kind, ids, fact_locale, run_id = item["kind"], item["ids"], item["locale"], item["run_id"]
        url = published_url(ids[0], fact_locale) if kind == "published_ledger" else source_url(ids, fact_locale)
        if item["valid"] and kind != "pending_seed":
            remember(ids, fact_locale, run_id, url)
            history_context.setdefault("known_namespaces", set()).add(item["namespace"])
        if unrelated(ids, fact_locale, url):
            continue
        if not item["valid"]:
            raise PublishBlocked("locale slot related pending identity is unknown")
        if kind != "seeded_translation":
            add(kind, ids, fact_locale, run_id, url)
    for row in ledger["translation_published_runs"]:
        ids, fact_locale = [row.get("article_id")], row.get("locale")
        if unrelated(ids, fact_locale, source_url(ids, fact_locale)):
            continue
        if not ids[0]:
            raise PublishBlocked("locale slot related translation ledger identity is unknown")
        add("published_translation_ledger", ids, fact_locale, row.get("run_id"), source_url(ids, fact_locale))

    jobs: list[dict[str, Any]] = []
    roots = [queue_root, *sorted((queue_root / "lanes").glob("*"))]
    for root in roots:
        for kind in ("approved", "outbox", "processing"):
            for path in sorted((root / kind).glob("*.json")):
                request = read(path)
                if not isinstance(request.get("namespace"), str):
                    raise PublishBlocked("locale slot queue work namespace is unknown")
                jobs.append({"kind": kind, "namespace": request["namespace"]})

    for path in sorted((queue_root / "runs").glob("*.json")):
        try:
            state = read(path)
        except PublishBlocked:
            hints = [fact for fact in named if fact["namespace"] == path.stem]
            if hints and all(unrelated(fact["ids"], fact["locale"], fact["url"]) for fact in hints):
                continue
            raise
        run_id = state.get("run_id")
        identity = state.get("identity_envelope")
        # 單純 run-ID reservation 尚無具名文章，不能占未知未來 topic。
        if state.get("status") == "reserved" and identity is None:
            continue
        try:
            if coordinator._verified_closed_run_history(queue_root, path, state, history_context):
                continue
        except ValueError as error:
            raise PublishBlocked(str(error)) from error
        if not isinstance(identity, dict) or not isinstance(identity.get("article_ids"), list):
            hints = [fact for fact in named if fact["namespace"] == path.stem]
            if hints and all(unrelated(fact["ids"], fact["locale"], fact["url"]) for fact in hints):
                continue
            raise PublishBlocked("locale slot queue article identity is unknown")
        ids = identity["article_ids"]
        if not ids or any(not isinstance(value, str) or not value for value in ids) or not isinstance(run_id, str):
            raise PublishBlocked("locale slot queue article identity is unknown")
        mode = identity.get("mode")
        if mode == "create":
            binding = state.get("create_input")
            fact_locale = (binding.get("source") or {}).get("locale") if isinstance(binding, dict) else "zh-TW"
        elif mode == "translate_existing":
            hints = [fact["locale"] for fact in named if fact["run_id"] == run_id]
            match = re.match(r"^auto-i18n-(en|ja|ko)-", run_id)
            fact_locale = state.get("locale") or (hints[0] if hints else match.group(1) if match else None)
        elif mode == "rewrite_existing_body":
            continue
        else:
            if article_id not in ids and target_url is None:
                continue
            raise PublishBlocked("locale slot related queue mode is unknown")
        run_dir = Path(str(state.get("run_dir") or ""))
        native_urls: list[tuple[list[str], str]] = []
        if mode == "create" and target_url is not None and fact_locale == locale:
            owner_brief = read(run_dir / "brief.json")
            if state.get("create_input") is not None:
                pipeline.validate_create_input(state, owner_brief)
            for article in owner_brief.get("articles", []):
                owner_target = article.get("target")
                if not isinstance(owner_target, dict) or owner_target.get("id") not in ids:
                    raise PublishBlocked("locale slot native target identity is unknown")
                url = ("" if locale == "zh-TW" else f"/{locale}") + _article_path(owner_target)
                native_urls.append(([owner_target["id"]], url))
                remember([owner_target["id"]], fact_locale, run_id, url)
            if not native_urls:
                raise PublishBlocked("locale slot native target identity is unknown")
            if all(unrelated(owner_ids, fact_locale, url) for owner_ids, url in native_urls):
                continue
        else:
            remember(ids, fact_locale, run_id, source_url(ids, fact_locale))
            if unrelated(ids, fact_locale, source_url(ids, fact_locale)):
                continue
        if not run_dir.is_dir():
            raise PublishBlocked("locale slot related run directory is unknown")
        namespace = hashlib.sha256(run_id.encode()).hexdigest()[:24]
        residual = (state.get("last_job_id") or state.get("result") or state.get("failed_external_job_replacement")
                    or state.get("error_code") or any(job["namespace"] == namespace for job in jobs)
                    or any(item.name not in {"brief.json", "public-brief.json", ".approved-stage.lock"} for item in run_dir.iterdir()))
        if state.get("status") == "failed" and not residual:
            continue
        if native_urls:
            for owner_ids, url in native_urls:
                add("queued_native_url", owner_ids, fact_locale, run_id, url)
        else:
            add("queued_native" if mode == "create" else "queued_translation", ids, fact_locale, run_id, source_url(ids, fact_locale))
    for job in jobs:
        hints = [fact for fact in named if fact["namespace"] == job["namespace"]]
        if not hints:
            raise PublishBlocked("locale slot executable work has no known metadata identity")
        for fact in hints:
            add(job["kind"], fact["ids"], fact["locale"], fact["run_id"], fact["url"])
    try:
        coordinator._assert_closed_history_unchanged(history_context)
    except ValueError as error:
        raise PublishBlocked(str(error)) from error
    return owners


def _validated_create_publication_input(
    repo_root: Path, state: dict[str, Any], candidate: dict[str, Any],
) -> dict[str, Any] | None:
    """凍結與補帳共用 retained brief／首次 state pin，不以最新資料重建歷史。"""
    try:
        path = Path(str(state["run_dir"])) / "brief.json"
        brief = _read_json(path) if path.is_file() else {}
        binding = pipeline.validate_registered_create_input(state, brief, repo_root=repo_root)
        if binding is not None:
            targets = {article["target"]["id"]: article["target"] for article in brief["articles"]}
            if (len(candidate["articles"]) != len(targets)
                    or any(article.get("id") not in targets
                           or any(article.get(key) != value for key, value in targets[article["id"]].items())
                           for article in candidate["articles"])):
                raise ValueError("create input target differs from candidate")
        return binding
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise PublishBlocked(f"create input validation failed: {error}") from error


def _record_invalid_candidate_policy_rejection(
    state_root: Path,
    phase: str,
    state_path: Path,
) -> Path | None:
    """只把已存在但不合 policy/schema 的 candidate 收斂為 terminal rejection。"""
    try:
        state = _read_json(state_path)
        if state.get("status") != "complete":
            return None
        run_dir = Path(str(state.get("run_dir") or ""))
        result = state.get("result") if isinstance(state.get("result"), dict) else {}
        candidate_path = Path(str(result.get("candidate") or run_dir / "candidate.json"))
        if not candidate_path.is_file():
            return None
        candidate = _read_json(candidate_path)
        pipeline.validate_candidate(candidate)
    except pipeline.CandidateValidationError as error:
        match = re.search(r": ([a-z0-9_]+)$", str(error))
        code = match.group(1) if match else "invalid_candidate_contract"
        finding = pipeline._policy_finding(
            str(candidate.get("run_id") or state.get("run_id") or ""),
            code,
            str(error),
        )
        return _record_policy_rejection(state_root, phase, state, candidate, [finding])
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return None


def _review_is_clean_approve(review: dict[str, Any]) -> bool:
    for item in review["articles"]:
        if item.get("verdict") != "APPROVE" or item.get("hard_failure") is True:
            return False
        if item.get("findings"):
            return False
    return True


def _article_path(article: dict[str, Any]) -> str:
    category = str(article["serial"]).rsplit("-", 1)[0]
    return f"/articles/{category}/{article['urlSlug']}"


def _assert_batch_unique(candidates: list[dict[str, Any]]) -> None:
    ids: set[tuple[str, str]] = set()
    paths: set[str] = set()
    paragraph_owners: dict[str, str] = {}
    articles: list[dict[str, Any]] = []
    for candidate in candidates:
        for article in candidate["articles"]:
            articles.append(article)
            article_id = str(article["id"])
            identity = (str(article.get("locale") or "zh-TW"), article_id)
            path = pipeline._article_route(article)
            if identity in ids:
                raise PublishBlocked(f"duplicate article id in publish batch: {article_id}")
            if path in paths:
                raise PublishBlocked(f"duplicate article path in publish batch: {path}")
            ids.add(identity)
            paths.add(path)
            for section in article["bodySections"]:
                for paragraph in section["paragraphs"]:
                    normalized = re.sub(r"\s+", "", str(paragraph))
                    if len(normalized) < 40:
                        continue
                    owner = paragraph_owners.get(normalized)
                    if owner and owner != article_id:
                        raise PublishBlocked(f"duplicate paragraph across batch: {owner} and {article_id}")
                    paragraph_owners[normalized] = article_id
    batch_codes = {"repeated_sentence", "templated_opening_pair"}
    findings = [
        finding
        for finding in pipeline.quality_findings(articles)
        if finding["code"] in batch_codes
    ]
    if findings:
        codes = ", ".join(sorted({finding["code"] for finding in findings}))
        raise PublishBlocked(f"batch writing policy findings: {codes}")


def _redraft_proof_object(path: Path) -> dict[str, Any]:
    value = _read_json(path)
    if type(value) is not dict:
        raise PublishBlocked("create redraft proof must be a JSON object")
    return value


def _validate_redraft_publication(
    repo_root: Path | None, queue_root: Path, state: dict[str, Any],
    candidate: dict[str, Any], review: dict[str, Any],
) -> None:
    """本輪新題只能消費同一新 run 的 Writer／Reviewer 成功原件。"""
    binding = state.get("create_input")
    locale = (binding.get("source") or {}).get("locale") if isinstance(binding, dict) else None
    native = locale in NATIVE_LOCALES
    run_id = str(state["run_id"])
    marked = "create_redraft" in state or run_id.startswith("redraft-new-v1-")
    if repo_root is None:
        if marked or native:
            raise PublishBlocked("create fresh proof requires source authority")
        return
    if not native:
        campaign = create_redraft.load_campaign(repo_root)
        if campaign is not None:
            controlled_ids = {item["article_id"] for key in ("ready", "held") for item in campaign[key]}
            marked = marked or any(article.get("id") in controlled_ids for article in candidate["articles"])
    run_dir = Path(str(state["run_dir"]))
    brief_path = run_dir / "brief.json"
    if not brief_path.is_file():
        if marked or native:
            raise PublishBlocked("create fresh proof brief is missing")
        return
    brief = _read_json(brief_path)
    if native:
        # 只排除中文campaign lineage；下方原fresh request/response重建證明仍完整執行。
        pipeline.validate_registered_create_input(state, brief, repo_root=repo_root)
        if any(article.get("locale") != locale for article in candidate["articles"]):
            raise PublishBlocked("native create candidate locale differs from registered source")
        expected_ids = [item["target"]["id"] for item in brief["articles"]]
    else:
        lineage = create_redraft.validate_lineage(repo_root, queue_root, state, brief)
        if lineage is None:
            if marked:
                raise PublishBlocked("create redraft candidate lacks required lineage")
            return
        expected_ids = [lineage["article_id"]]
    if (run_dir.name != run_id or run_dir.resolve() != run_dir
            or [article["id"] for article in candidate["articles"]] != expected_ids):
        raise PublishBlocked("create redraft candidate identity differs")
    evidence = _redraft_proof_object(run_dir / "run-evidence.json")
    digest = lambda value: hashlib.sha256(pipeline.compact_json_bytes(value)).hexdigest()
    if (evidence.get("run_id") != run_id or evidence.get("mode") != "create"
            or evidence.get("candidate_sha256") != digest(candidate)
            or evidence.get("review_sha256") != digest(review)
            or type(evidence.get("attempts")) is not int or evidence["attempts"] < 1):
        raise PublishBlocked("create redraft evidence is not bound to candidate and review")
    attempt = run_dir / "attempts" / f"{evidence['attempts']:02d}"
    if (_read_json(attempt / "candidate.json") != candidate
            or _read_json(attempt / "review.json") != review):
        raise PublishBlocked("create redraft attempt output differs")
    today = datetime.now(CONTINUOUS_TIMEZONE).date().isoformat()
    if not native and any(article.get("published") != today or article.get("updated") != today
                          for article in candidate["articles"]):
        raise PublishBlocked("create redraft first publication date requires a fresh review")
    namespace = hashlib.sha256(run_id.encode()).hexdigest()[:24]
    model_routes = pipeline.model_route_config_from_environment().routes
    consumed_models: set[str] = set()
    lane_root = queue_root / "lanes" / "new"

    def load_external(number: int, role: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        directory = run_dir / "attempts" / f"{number:02d}"
        operation = _redraft_proof_object(directory / f"{role}-operation.json")
        if (operation.get("role") != role or operation.get("model") not in model_routes[role]
                or operation.get("schema_sha256") != digest(schema)):
            raise PublishBlocked("create redraft operation differs from original prompt or schema")
        identity = operation.get("outbox")
        if operation.get("status") == "error" and role == "writer":
            # 原 broker schema repair 沒有成功 outbox receipt；由固定 request 摘要找回原失敗。
            request_hash = operation.get("request_sha256")
            transport_attempts = operation.get("transport_attempts")
            if (re.fullmatch(r"[0-9a-f]{64}", str(request_hash or "")) is None
                    or type(transport_attempts) is not int
                    or not 1 <= transport_attempts <= gemini_outbox.OUTBOX_MAX_TRANSPORT_RETRIES + 1):
                raise PublishBlocked("create redraft schema failure request differs")
            # 沿原 outbox job 身分公式定位；下面仍驗原 request 的完整 prompt/schema。
            job_id = (request_hash[:40] if transport_attempts == 1 else hashlib.sha256(
                f"{request_hash}:{transport_attempts - 1}".encode("ascii")
            ).hexdigest()[:40])
        else:
            if (operation.get("status") != "success" or type(identity) is not dict
                    or identity.get("namespace") != namespace):
                raise PublishBlocked("create redraft lacks fresh Writer or Reviewer operation")
            job_id = identity.get("job_id")
        if re.fullmatch(r"[0-9a-f]{40}", str(job_id or "")) is None:
            raise PublishBlocked("create redraft operation job identity differs")
        request_path = gemini_outbox._known_external_request_path(lane_root, job_id)
        if request_path is None or request_path.is_symlink() or not request_path.is_file():
            raise PublishBlocked("create redraft request is missing")
        request = gemini_outbox.read_closed_json_artifact(
            request_path, max_bytes=gemini_outbox.MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES,
            label="create redraft request",
        )
        if type(request) is not dict:
            raise PublishBlocked("create redraft request must be a JSON object")
        gemini_outbox.validate_external_request(request)
        if (request["job_id"] != job_id or request["namespace"] != namespace or request["role"] != role
                or request["model"] != operation["model"]
                or request["prompt_sha256"] != operation.get("prompt_sha256")
                or request["schema_sha256"] != operation.get("schema_sha256")
                or not pipeline.model_prompt_matches(request["prompt"], prompt)
                or request["response_schema"] != schema):
            raise PublishBlocked("create redraft request differs from original prompt or schema")
        if operation.get("status") == "error":
            if request["request_sha256"] != operation.get("request_sha256"):
                raise PublishBlocked("create redraft schema failure identity differs")
            _redraft_proof_object(lane_root / "failed" / f"{job_id}.json")
            try:
                gemini_outbox.consume_external_response(lane_root, request)
            except gemini_outbox.ExternalWriterSchemaInvalid:
                raise
            except gemini_outbox.ExternalJobFailed as error:
                raise PublishBlocked("create redraft Writer failure proof rejected") from error
            raise PublishBlocked("create redraft Writer failure is not a schema rejection")
        external_name = "external-candidate.json" if role == "writer" else "external-review.json"
        raw = _redraft_proof_object(directory / external_name)
        response = _redraft_proof_object(lane_root / "inbox" / f"{job_id}.json")
        if (request["request_sha256"] != identity.get("request_sha256")
                or identity.get("result_sha256") != digest(raw)
                or response.get("job_id") != request["job_id"]
                or response.get("request_sha256") != request["request_sha256"]
                or response.get("model") != request["model"]
                or response.get("result") != raw):
            raise PublishBlocked("create redraft request or response identity differs")
        consumed_models.add(request["model"])
        return raw

    reconstructed, reconstructed_review, content_repairs, schema_repairs = pipeline.reconstruct_create_outputs(
        brief, evidence["attempts"], load_external, run_dir=run_dir,
    )
    if reconstructed != candidate or reconstructed_review != review:
        raise PublishBlocked("create redraft external outputs differ from final candidate or review")
    if (evidence.get("content_repairs_used") != content_repairs
            or evidence.get("schema_repairs_used") != schema_repairs):
        raise PublishBlocked("create redraft repair counts differ from external outputs")
    if len(consumed_models) != 2:
        raise PublishBlocked("create redraft requires distinct Writer and Reviewer models")



def collect_ready_runs(
    queue_root: Path,
    state_root: Path,
    *,
    limit: int = DEFAULT_MAX_RUNS,
    repo_root: Path | None = None,
    exact_run_ids: Iterable[str] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    ledger = _load_ledger(state_root)
    quarantined = {str(item.get("run_id")) for item in ledger["quarantined_runs"]}
    campaign = create_redraft.load_campaign(repo_root) if repo_root is not None else None
    retired = create_redraft.retired_run_ids(campaign) if campaign is not None else set()
    ready: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    reference_articles = (
        pipeline.load_publication_reference_corpus(repo_root)
        if repo_root is not None
        else None
    )
    for state_path in _selected_run_files(
        queue_root, state_root, "create", selected_run_ids
    ):
        if _read_json(state_path).get("run_id") in retired:
            continue
        try:
            state, candidate, review = _load_completed_run(state_path)
        except PublishBlocked:
            _record_invalid_candidate_policy_rejection(state_root, "create", state_path)
            continue
        run_id = str(state["run_id"])
        if candidate.get("mode") in {"translate_existing", "rewrite_existing_body"}:
            continue
        if candidate.get("mode") != "create":
            _record_quarantine(state_root, state, "publisher only supports create mode")
            continue
        article_ids = sorted(str(article["id"]) for article in candidate["articles"])
        lifecycle = _ledger_run_lifecycle(ledger, run_id=run_id, article_ids=article_ids)
        if lifecycle in {"published", "superseded"} or run_id in quarantined:
            continue
        if not _retry_eligible(state_root, "create", run_id):
            continue
        if not _review_is_clean_approve(review):
            _record_quarantine(state_root, state, REVIEWER_QUARANTINE_REASON)
            continue
        try:
            _validate_redraft_publication(repo_root, queue_root, state, candidate, review)
        except (OSError, KeyError, TypeError, ValueError, PublishBlocked):
            _record_quarantine(state_root, state, "create redraft fresh Writer/Reviewer proof rejected")
            continue
        findings = (
            pipeline.quality_findings(
                candidate["articles"],
                reference_articles=reference_articles,
            )
            if reference_articles
            else pipeline.quality_findings(candidate["articles"])
        )
        if findings:
            _record_policy_rejection(state_root, "create", state, candidate, findings)
            continue
        ready.append((state, candidate, review))
        if len(ready) >= limit:
            break
    _assert_batch_unique([candidate for _, candidate, _ in ready])
    return ready


def collect_ready_translation_runs(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    limit: int = DEFAULT_MAX_RUNS,
    exact_run_ids: Iterable[str] | None = None,
    lane: str | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """只收乾淨通過的單語 run；其餘保留並移入待修清單。"""
    if lane is not None and lane not in {"i18n-new", "i18n-rewrite"}:
        raise PublishBlocked("translation lane selector is invalid")
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    ledger = _load_ledger(state_root)
    published = {str(item.get("run_id")) for item in ledger["translation_published_runs"]}
    deferred = {str(item.get("run_id")) for item in ledger["translation_deferred_runs"]}
    quarantined = {str(item.get("run_id")) for item in ledger["quarantined_runs"]}
    ready: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for state_path in _selected_run_files(
        queue_root, state_root, "translation", selected_run_ids
    ):
        try:
            state = _read_json(state_path)
            if lane is not None and state.get("lane") != lane:
                continue
            run_id = str(state.get("run_id") or "")
            run_dir = Path(str(state.get("run_dir") or ""))
            brief_path = run_dir / "brief.json"
            if not run_id or not brief_path.is_file():
                continue
            brief = multilingual.read_translation_brief_payload(brief_path)
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if brief.get("mode") != "translate_existing" or run_id in published or run_id in quarantined:
            continue
        stage_present = (run_dir / "editorial-staging" / "current.json").exists()
        if run_id in deferred and not stage_present:
            continue
        if not _retry_eligible(state_root, "translation", run_id):
            continue
        if state.get("status") == "failed":
            if run_id in deferred:
                continue
            _record_translation_deferred(state_root, run_id, f"run failed: {state.get('error_type') or 'unknown'}")
            continue
        if state.get("status") != "complete":
            continue
        try:
            result = state.get("result") if isinstance(state.get("result"), dict) else {}
            candidate_path = Path(str(result.get("candidate") or run_dir / "candidate.json"))
            candidate = _read_json(candidate_path)
            review = _read_json(run_dir / "review.json")
            if candidate.get("run_id") != run_id or review.get("run_id") != run_id:
                raise ValueError("translation run id drift")
            multilingual.validate_translation_candidate(brief, candidate)
            pipeline.validate_review(review, candidate["articles"])
        except (OSError, json.JSONDecodeError, ValueError) as error:
            if stage_present:
                continue
            _record_translation_deferred(state_root, run_id, f"invalid translation result: {type(error).__name__}")
            continue
        approved_stage: dict[str, Any] | None = None
        if stage_present or not _review_is_clean_approve(review):
            try:
                approved_stage = multilingual.load_approved_edited_candidate_stage(run_dir)
                seal = approved_stage["seal"]
                terminal_owner = seal["terminal_owner"]
                if run_id in deferred and not (
                    terminal_owner["kind"] == "native_approved_attempt"
                    and multilingual._duplicate_existing_deferral(ledger, run_id, seal.get("public_replacement"))
                ):
                    continue
                if (
                    _file_sha256(_ledger_path(state_root)) != seal["publisher_ledger_sha256"]
                    or _file_sha256(state_path) != seal["queue_state_sha256"]
                    or _file_sha256(run_dir / "candidate.json") != terminal_owner["root_candidate_sha256"]
                    or _file_sha256(run_dir / "review.json") != terminal_owner["root_review_sha256"]
                    or (
                        terminal_owner["kind"] == "continuation_generation"
                        and _file_sha256(run_dir / "continuation" / "state.json")
                        != terminal_owner["continuation_state_sha256"]
                    )
                    or (
                        terminal_owner["kind"] == "replacement_attempt"
                        and _file_sha256(state_path) != terminal_owner["replacement_state_sha256"]
                    )
                ):
                    raise ValueError("approved edited stage current locks differ")
                if terminal_owner["kind"] == "native_approved_attempt":
                    multilingual._locale_replacement_plan(repo_root, seal["public_replacement"],
                        approved_stage["candidate"]["articles"][0], run_id)
                candidate = approved_stage["candidate"]
                review = approved_stage["review"]
            except (OSError, json.JSONDecodeError, ValueError):
                if stage_present and (run_id in deferred or _review_is_clean_approve(review)):
                    continue
                _record_translation_deferred(state_root, run_id, "translation reviewer did not cleanly approve")
                continue
        findings = multilingual.translation_findings(brief, candidate["articles"])
        if findings:
            if approved_stage and approved_stage["seal"]["terminal_owner"]["kind"] == "native_approved_attempt":
                continue
            _record_translation_deferred(state_root, run_id, f"translation deterministic findings: {len(findings)}")
            continue
        source_current = True
        try:
            for target in brief["articles"]:
                multilingual.validate_source_contract(target.get("source"))
                current = multilingual.load_source_article(repo_root, str(target["source_article_id"]))
                if multilingual.source_sha256(current) != target["source_sha256"]:
                    source_current = False
                    break
        except (OSError, subprocess.CalledProcessError, ValueError):
            source_current = False
        if not source_current:
            if approved_stage and approved_stage["seal"]["terminal_owner"]["kind"] == "native_approved_attempt":
                continue
            _record_translation_deferred(state_root, run_id, "translation source drift")
            continue
        if approved_stage is not None:
            state = {
                **state,
                "_approved_revision_stage": {
                    "receipt_sha256": approved_stage["receipt_sha256"],
                    "terminal_owner": approved_stage["seal"]["terminal_owner"],
                    "public_replacement": approved_stage["seal"].get("public_replacement"),
                    "formal_job_id": approved_stage["seal"]["formal_job_id"],
                    "formal_request_sha256": approved_stage["seal"]["formal_request_sha256"],
                    "approved_candidate_file_sha256": approved_stage["seal"]["approved_candidate_file_sha256"],
                    "approved_article_sha256": approved_stage["seal"]["approved_article_sha256"],
                    "approved_review_file_sha256": approved_stage["seal"]["approved_review_file_sha256"],
                    "formal_review_result_sha256": approved_stage["seal"]["formal_review_result_sha256"],
                },
            }
        ready.append((state, brief, candidate, review))
        if len(ready) >= limit:
            break
    return ready


def _assert_exact_fresh_ja_translation_run(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    run_id: str | None,
) -> str:
    """驗證單一全新 JA／i18n-new run，避免 exact selector 退化成廣域掃描。"""
    if type(run_id) is not str or EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise PublishBlocked("exact fresh JA selector must name exactly one valid run id")
    if "replacement" in run_id.lower():
        raise PublishBlocked("exact fresh JA selector rejects replacement lineage")
    state_paths = _selected_run_files(
        queue_root,
        state_root,
        "translation",
        frozenset({run_id}),
    )
    if not state_paths:
        raise PublishBlocked("exact fresh JA run id was not found")
    if len(state_paths) != 1:
        raise PublishBlocked("exact fresh JA selector matched multiple runs")
    try:
        state = _read_json(state_paths[0])
        if state.get("run_id") != run_id:
            raise PublishBlocked("exact fresh JA run state identity differs")
        if state.get("status") != "complete":
            raise PublishBlocked("exact fresh JA run is not complete")
        if any(state.get(key) for key in ("replacement_of", "replaces", "replaced_by")):
            raise PublishBlocked("exact fresh JA selector rejects replacement lineage")
        if _retry_path(state_root, "translation", run_id).exists():
            raise PublishBlocked("exact fresh JA selector rejects old retry run")
        run_dir = Path(str(state.get("run_dir") or ""))
        brief = multilingual.read_translation_brief_payload(run_dir / "brief.json")
    except PublishBlocked:
        raise
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise PublishBlocked("exact fresh JA run metadata is unreadable") from error
    if brief.get("run_id") != run_id or brief.get("mode") != "translate_existing":
        raise PublishBlocked("exact fresh JA run is not a translation run")
    articles = brief.get("articles")
    if not isinstance(articles, list) or not articles:
        raise PublishBlocked("exact fresh JA translation brief has no articles")
    if any(not isinstance(article, dict) or article.get("locale") != "ja" for article in articles):
        raise PublishBlocked("exact fresh JA selector must be JA only")
    legacy_ids = legacy_article_ids(repo_root)
    if any(str(article.get("source_article_id") or "") in legacy_ids for article in articles):
        raise PublishBlocked("exact fresh JA selector requires i18n-new, not i18n-rewrite")
    ledger = _load_ledger(state_root)
    recorded = {
        str(item.get("run_id") or "")
        for key in ("translation_published_runs", "translation_deferred_runs")
        for item in ledger[key]
    }
    if run_id in recorded:
        raise PublishBlocked("exact fresh JA selector rejects old terminal run")
    return run_id


def publish_exact_fresh_ja_translation_run(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    run_id: str | None,
    *,
    dry_run: bool = False,
    push: bool = False,
    run_tests: bool = True,
    release_gate: bool = True,
) -> dict[str, Any]:
    """僅將指定的新 JA／i18n-new run 交給既有 publisher transaction。"""
    selected_run_id = _assert_exact_fresh_ja_translation_run(
        repo_root,
        queue_root,
        state_root,
        run_id,
    )
    return publish_ready_translation_runs(
        repo_root,
        queue_root,
        state_root,
        max_runs=1,
        dry_run=dry_run,
        push=push,
        run_tests=run_tests,
        release_gate=release_gate,
        exact_run_ids=[selected_run_id],
    )


def prepare_exact_fresh_ja_translation_run(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    source_run_id: str | None,
    article_id: str | None,
    *, publisher_journal: MutationJournal | None = None,
) -> dict[str, str]:
    """以既有 queue contract 建立一個 fresh JA run，並回傳唯一可重算的 run ID。"""
    if type(source_run_id) is not str or EXACT_RUN_ID_PATTERN.fullmatch(source_run_id) is None:
        raise PublishBlocked("exact fresh JA source run id must be valid")
    if type(article_id) is not str or not article_id.strip():
        raise PublishBlocked("exact fresh JA article id must be non-empty")
    if "replacement" in source_run_id.lower():
        raise PublishBlocked("exact fresh JA selector rejects replacement lineage")
    if article_id in legacy_article_ids(repo_root):
        raise PublishBlocked("exact fresh JA selector requires i18n-new, not i18n-rewrite")
    run_id = multilingual.translation_run_id(source_run_id, article_id, "ja")
    if _selected_run_files(queue_root, state_root, "translation", frozenset({run_id})):
        raise PublishBlocked("exact fresh JA selector rejects existing run")
    records = multilingual.enqueue_article_translations(
        repo_root,
        queue_root,
        source_run_id=source_run_id,
        article_id=article_id,
        locales=["ja"],
        lane="i18n-new",
        publisher_state_root=state_root, publisher_journal=publisher_journal,
    )
    if len(records) != 1 or records[0].get("locale") != "ja":
        raise PublishBlocked("exact fresh JA queue registration was not singular")
    record = records[0]
    if record.get("run_id") != run_id:
        raise PublishBlocked("exact fresh JA queue registration run id differs")
    return record


def _load_rewrite_brief(run_dir: Path, run_id: str) -> dict[str, Any]:
    brief_path = run_dir / "brief.json"
    if not brief_path.is_file():
        raise PublishBlocked(f"rewrite brief is missing for {run_id}")
    brief = _read_json(brief_path)
    if brief.get("run_id") != run_id:
        raise PublishBlocked(f"rewrite brief run id drift for {run_id}")
    pipeline.validate_rewrite_brief(brief)
    return brief


def _rewrite_findings_for_run(
    candidate: dict[str, Any],
    brief: dict[str, Any],
    *,
    reference_articles: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    if not reference_articles:
        quality, uniqueness = pipeline.rewrite_aggregate_findings(
            brief,
            candidate["articles"],
        )
    else:
        quality, uniqueness = pipeline.rewrite_aggregate_findings(
            brief,
            candidate["articles"],
            reference_articles=reference_articles,
        )
    return [*quality, *uniqueness]


def collect_ready_rewrite_runs(
    queue_root: Path,
    state_root: Path,
    *,
    limit: int = DEFAULT_MAX_RUNS,
    allowed_article_ids: set[str] | None = None,
    repo_root: Path | None = None,
    exact_run_ids: Iterable[str] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]]:
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    ledger = _load_ledger(state_root)
    released = {str(item.get("run_id")) for item in ledger["rewrite_released_runs"]}
    quarantined = _rewrite_quarantined_run_ids(ledger)
    ready: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    seen_article_ids: set[str] = set()
    seen_body_hashes: dict[str, str] = {}
    reference_articles = (
        pipeline.load_publication_reference_corpus(repo_root)
        if repo_root is not None
        else None
    )
    for state_path in _selected_run_files(
        queue_root, state_root, "rewrite", selected_run_ids
    ):
        try:
            state, candidate, review = _load_completed_run(state_path)
        except PublishBlocked:
            _record_invalid_candidate_policy_rejection(state_root, "rewrite", state_path)
            continue
        run_id = str(state["run_id"])
        if run_id in released or run_id in quarantined or candidate.get("mode") != "rewrite_existing_body":
            continue
        if not _retry_eligible(state_root, "rewrite", run_id):
            continue
        candidate_article_ids = {str(article["article_id"]) for article in candidate["articles"]}
        if allowed_article_ids is not None and not candidate_article_ids <= allowed_article_ids:
            continue
        if not _review_is_clean_approve(review):
            continue
        run_dir = Path(str(state["run_dir"]))
        brief = _load_rewrite_brief(run_dir, run_id)
        findings = _rewrite_findings_for_run(
            candidate,
            brief,
            reference_articles=reference_articles,
        )
        if findings:
            _record_policy_rejection(state_root, "rewrite", state, candidate, findings)
            continue
        for article in candidate["articles"]:
            article_id = str(article["article_id"])
            if article_id in seen_article_ids:
                raise PublishBlocked(f"duplicate rewrite article id in release batch: {article_id}")
            body_hash = pipeline.body_sha256(article["bodySections"])
            owner = seen_body_hashes.get(body_hash)
            if owner:
                raise PublishBlocked(f"duplicate rewrite body across batch: {owner} and {article_id}")
            seen_article_ids.add(article_id)
            seen_body_hashes[body_hash] = article_id
        ready.append((state, candidate, review, brief))
        if len(ready) >= limit:
            break
    return ready


def _filter_rewrite_runs_with_current_sources(
    repo_root: Path,
    state_root: Path,
    ready: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]],
    *,
    quarantine: bool,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]]:
    filtered: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for state, candidate, review, brief in ready:
        try:
            _assert_rewrite_source_matches(repo_root, [candidate])
        except PublishBlocked as exc:
            if quarantine:
                _record_quarantine(state_root, state, str(exc))
            continue
        filtered.append((state, candidate, review, brief))
    return filtered


def summarize_legacy_rewrite_backlog(
    queue_root: Path,
    state_root: Path,
    *,
    allowed_article_ids: set[str],
    legacy_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ledger = _load_ledger(state_root)
    released = {str(item.get("run_id")) for item in ledger["rewrite_released_runs"]}
    quarantined = _rewrite_quarantined_run_ids(ledger)
    summary = {
        "released": 0,
        "quarantined": 0,
        "clean_approve": 0,
        "publish_ready": 0,
        "retry_deferred": 0,
        "retry_exhausted": 0,
        "retry_non_retryable": 0,
        "retry_invalid": 0,
        "reject": 0,
        "active_or_incomplete": 0,
        "non_legacy": 0,
        "legacy_total": len(legacy_records) if legacy_records is not None else len(allowed_article_ids),
        "attempted": 0,
        "unattempted": 0,
        "clean_approve_run_ids": [],
        "publish_ready_run_ids": [],
        "retry_deferred_run_ids": [],
        "retry_exhausted_run_ids": [],
        "retry_non_retryable_run_ids": [],
        "retry_invalid_run_ids": [],
        "reject_run_ids": [],
        "unattempted_articles": [],
    }
    attempted_article_ids: set[str] = set()
    for state_path in _run_files(queue_root):
        try:
            raw_state = _read_json(state_path)
        except (OSError, json.JSONDecodeError):
            continue
        if raw_state.get("status") != "complete":
            run_id = str(raw_state.get("run_id") or "")
            run_dir = Path(str(raw_state.get("run_dir") or ""))
            try:
                brief = _load_rewrite_brief(run_dir, run_id)
            except (PublishBlocked, ValueError):
                continue
            brief_article_ids = {str(article["article_id"]) for article in brief["articles"]}
            if not brief_article_ids <= allowed_article_ids:
                summary["non_legacy"] += 1
                continue
            attempted_article_ids.update(brief_article_ids)
            summary["active_or_incomplete"] += 1
            continue
        try:
            state, candidate, review = _load_completed_run(state_path)
        except PublishBlocked:
            run_id = str(raw_state.get("run_id") or "")
            run_dir = Path(str(raw_state.get("run_dir") or ""))
            try:
                brief = _load_rewrite_brief(run_dir, run_id)
            except (PublishBlocked, ValueError):
                continue
            brief_article_ids = {str(article["article_id"]) for article in brief["articles"]}
            if not brief_article_ids <= allowed_article_ids:
                summary["non_legacy"] += 1
                continue
            attempted_article_ids.update(brief_article_ids)
            summary["active_or_incomplete"] += 1
            continue
        if candidate.get("mode") != "rewrite_existing_body":
            continue
        run_id = str(state["run_id"])
        candidate_article_ids = {str(article["article_id"]) for article in candidate["articles"]}
        if not candidate_article_ids <= allowed_article_ids:
            summary["non_legacy"] += 1
            continue
        attempted_article_ids.update(candidate_article_ids)
        if run_id in quarantined:
            summary["quarantined"] += 1
            continue
        if run_id in released:
            summary["released"] += 1
            continue
        run_dir = Path(str(state["run_dir"]))
        try:
            brief = _load_rewrite_brief(run_dir, run_id)
        except PublishBlocked:
            summary["active_or_incomplete"] += 1
            continue
        if _review_is_clean_approve(review) and not _rewrite_findings_for_run(candidate, brief):
            summary["clean_approve"] += 1
            summary["clean_approve_run_ids"].append(run_id)
            retry_eligibility = _retry_eligibility(
                state_root,
                "rewrite",
                run_id,
            )
            count_key = (
                "publish_ready"
                if retry_eligibility == "eligible"
                else f"retry_{retry_eligibility}"
            )
            summary[count_key] += 1
            summary[f"{count_key}_run_ids"].append(run_id)
        else:
            summary["reject"] += 1
            summary["reject_run_ids"].append(run_id)
    summary["attempted"] = len(attempted_article_ids)
    if legacy_records is not None:
        unattempted_records = [record for record in legacy_records if str(record.get("id") or "") not in attempted_article_ids]
        summary["unattempted"] = len(unattempted_records)
        summary["unattempted_articles"] = [_legacy_article_summary(record) for record in unattempted_records]
    else:
        summary["unattempted"] = max(0, len(allowed_article_ids) - len(attempted_article_ids))
    summary["repair_rejects_allowed"] = (
        summary["clean_approve"] == 0
        and summary["active_or_incomplete"] == 0
        and summary["unattempted"] == 0
        and summary["reject"] > 0
    )
    return summary


def _version_file_value(repo_root: Path) -> str:
    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "(\d+)\.(\d+)\.(\d+)"$', pyproject, flags=re.MULTILINE)
    if not match:
        raise PublishBlocked("pyproject version is missing")
    pyproject_version = ".".join(match.groups())
    try:
        package = json.loads((repo_root / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PublishBlocked("package version is unreadable") from error
    package_version = package.get("version") if isinstance(package, dict) else None
    if package_version != pyproject_version:
        raise PublishBlocked("package and pyproject versions differ")
    return pyproject_version


def _semver_tags(output: str, *, remote: bool) -> tuple[str, ...]:
    tags: set[str] = set()
    for line in output.splitlines():
        value = line.split()[-1] if remote and line.split() else line.strip()
        if value.startswith("refs/tags/"):
            value = value.removeprefix("refs/tags/")
        value = value.removesuffix("^{}")
        if re.fullmatch(r"v\d+\.\d+\.\d+", value):
            tags.add(value)
    return tuple(
        sorted(
            tags,
            key=lambda tag: tuple(int(part) for part in tag[1:].split(".")),
        )
    )


def _release_tag_snapshot(
    repo_root: Path, git: GitRunner
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    local_tags = _semver_tags(
        git(
            repo_root,
            ["for-each-ref", "--format=%(refname:short)", "refs/tags"],
            None,
        ),
        remote=False,
    )
    remote_tags = _semver_tags(
        git(
            repo_root,
            ["ls-remote", "--tags", "origin", "refs/tags/v*"],
            None,
        ),
        remote=True,
    )
    return local_tags, remote_tags


def plan_release_namespace(
    repo_root: Path, git: GitRunner = run_git
) -> ReleaseNamespacePlan:
    base_version = _version_file_value(repo_root)
    match = SEMVER_PATTERN.fullmatch(base_version)
    if match is None:
        raise PublishBlocked("release version is invalid")
    local_tags, remote_tags = _release_tag_snapshot(repo_root, git)
    occupied_versions = tuple(
        tag[1:]
        for tag in sorted(
            set(local_tags) | set(remote_tags),
            key=lambda tag: tuple(int(part) for part in tag[1:].split(".")),
        )
    )
    occupied = set(occupied_versions)
    major, minor, patch = (int(value) for value in match.groups())
    while True:
        patch += 1
        selected_version = f"{major}.{minor}.{patch}"
        if selected_version not in occupied:
            break
    return ReleaseNamespacePlan(
        base_version=base_version,
        selected_version=selected_version,
        selected_tag=f"v{selected_version}",
        occupied_versions=occupied_versions,
        local_tags=local_tags,
        remote_tags=remote_tags,
    )


def _revalidate_release_namespace_plan(
    repo_root: Path,
    plan: ReleaseNamespacePlan,
    git: GitRunner,
) -> None:
    if _version_file_value(repo_root) != plan.selected_version:
        raise PublishBlocked("frozen release version drifted before commit")
    local_tags, remote_tags = _release_tag_snapshot(repo_root, git)
    if local_tags != plan.local_tags or remote_tags != plan.remote_tags:
        raise PublishBlocked("release tag namespace drifted before commit")
    if plan.selected_tag in set(local_tags) | set(remote_tags):
        raise PublishBlocked("selected release tag is no longer free")


def _bump_patch_version(repo_root: Path, plan: ReleaseNamespacePlan) -> str:
    if _version_file_value(repo_root) != plan.base_version:
        raise PublishBlocked("frozen release base version drifted before write")
    version = plan.selected_version
    pyproject = repo_root / "pyproject.toml"
    package = repo_root / "package.json"
    pyproject.write_text(
        re.sub(r'^version = "\d+\.\d+\.\d+"$', f'version = "{version}"', pyproject.read_text(encoding="utf-8"), flags=re.MULTILINE),
        encoding="utf-8",
    )
    package_payload = json.loads(package.read_text(encoding="utf-8"))
    package_payload["version"] = version
    package.write_text(json.dumps(package_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return version


def _public_article_count(repo_root: Path) -> int:
    return len(pipeline._registry_inventory(repo_root))


def _serial_sort_key(record: dict[str, Any]) -> tuple[str, int, str]:
    serial = _record_serial(record)
    match = re.fullmatch(r"(.+)-(\d+)", serial)
    if not match:
        return serial, 0, str(record.get("id") or "")
    return match.group(1), int(match.group(2)), str(record.get("id") or "")


def _record_serial(record: dict[str, Any]) -> str:
    if record.get("serial"):
        return str(record["serial"])
    path = str(record.get("path") or "")
    if path:
        return path.rstrip("/").rsplit("/", 1)[-1]
    return str(record.get("id") or "")


def _record_category(record: dict[str, Any]) -> str:
    if record.get("articleCategory") or record.get("product"):
        return str(record.get("articleCategory") or record.get("product"))
    path = str(record.get("path") or "")
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 3 and parts[0] == "articles":
        return parts[1]
    return "unknown"


def legacy_article_records(repo_root: Path) -> list[dict[str, Any]]:
    records = pipeline._registry_inventory(repo_root)
    if len(records) < LEGACY_ARTICLE_COUNT_CUTOFF:
        raise PublishBlocked(f"registry has fewer articles than legacy cutoff: {len(records)} < {LEGACY_ARTICLE_COUNT_CUTOFF}")
    return sorted(records[:LEGACY_ARTICLE_COUNT_CUTOFF], key=_serial_sort_key)


def legacy_article_ids(repo_root: Path) -> set[str]:
    return {str(record["id"]) for record in legacy_article_records(repo_root)}


def _legacy_article_summary(record: dict[str, Any]) -> dict[str, str]:
    return {
        "id": str(record.get("id") or ""),
        "serial": _record_serial(record),
        "category": _record_category(record),
        "path": str(record.get("path") or ""),
        "title": str(record.get("title") or ""),
    }


def legacy_serial_report(repo_root: Path) -> dict[str, Any]:
    records = legacy_article_records(repo_root)
    by_category: dict[str, list[str]] = {}
    for record in records:
        by_category.setdefault(_record_category(record), []).append(_record_serial(record))
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "LEGACY_SERIAL_REPORT",
        "legacy_cutoff_count": LEGACY_ARTICLE_COUNT_CUTOFF,
        "legacy_cutoff_reason": LEGACY_CUTOFF_REASON,
        "legacy_article_count": len(records),
        "serials_by_category": {key: sorted(value, key=lambda serial: _serial_sort_key({"serial": serial, "id": serial})) for key, value in sorted(by_category.items())},
    }


def _prepend_changelog(repo_root: Path, *, version: str, article_count: int, run_ids: list[str], evidence_path: str) -> None:
    changelog = repo_root / "CHANGELOG.md"
    body = changelog.read_text(encoding="utf-8")
    today = date.today().isoformat()
    section = "\n".join(
        [
            f"## [{version}] - {today}",
            "",
            f"- Release tag：`v{version}`",
            f"- 公開文章總數：{article_count}",
            f"- 發布範圍：自動發布 Gemini Reviewer APPROVE 且 deterministic gate 通過的新文章 {len(run_ids)} 個 run；run_id：{', '.join(run_ids)}。",
            "- 驗證：publisher clean-origin gate、Reviewer hash gate、deterministic quality gate、batch uniqueness gate、focused article pipeline tests 與 release record gate。",
            f"- 證據：`{evidence_path}`",
            "",
        ]
    )
    changelog.write_text(body.replace("\n## [", "\n" + section + "\n## [", 1), encoding="utf-8")


def _prepend_rewrite_changelog(repo_root: Path, *, version: str, article_count: int, run_ids: list[str], article_ids: list[str], evidence_path: str) -> None:
    changelog = repo_root / "CHANGELOG.md"
    body = changelog.read_text(encoding="utf-8")
    today = date.today().isoformat()
    section = "\n".join(
        [
            f"## [{version}] - {today}",
            "",
            f"- Release tag：`v{version}`",
            f"- 公開文章總數：{article_count}（舊文重寫，不新增 registry 條目）",
            f"- 發布範圍：套用 Gemini Reviewer APPROVE 且 deterministic gate 通過的舊文 body override {len(article_ids)} 篇；run_id：{', '.join(run_ids)}。",
            "- 驗證：publisher clean-origin gate、Reviewer hash gate、rewrite deterministic gate、source body drift gate、focused article pipeline tests 與 release record gate。",
            f"- 證據：`{evidence_path}`",
            "",
        ]
    )
    changelog.write_text(body.replace("\n## [", "\n" + section + "\n## [", 1), encoding="utf-8")


def _prepend_translation_changelog(
    repo_root: Path,
    *,
    version: str,
    article_count: int,
    run_ids: list[str],
    locales: list[str],
    evidence_path: str,
) -> None:
    changelog = repo_root / "CHANGELOG.md"
    body = changelog.read_text(encoding="utf-8")
    today = date.today().isoformat()
    section = "\n".join(
        [
            f"## [{version}] - {today}",
            "",
            f"- Release tag：`v{version}`",
            f"- 公開文章總數：{article_count}（新增多語版本，不新增繁中 registry 條目）",
            f"- 發布範圍：發布通過母語品質、Reviewer 與 deterministic gate 的多語文章 {len(run_ids)} 個 run；語系：{', '.join(locales)}；run_id：{', '.join(run_ids)}。",
            "- 驗證：publisher clean-origin gate、來源漂移 gate、多語 deterministic gate、focused multilingual pipeline tests 與 release record gate。",
            f"- 證據：`{evidence_path}`",
            "",
        ]
    )
    changelog.write_text(body.replace("\n## [", "\n" + section + "\n## [", 1), encoding="utf-8")


def _rewrite_release_article_ids(queue_root: Path, run_id: str) -> list[str]:
    """從保留的 rewrite candidate 回溯舊 release 的文章 ID。"""
    for state_path in _run_files(queue_root):
        try:
            state = _read_json(state_path)
            if str(state.get("run_id") or "") != run_id:
                continue
            run_dir = Path(str(state["run_dir"]))
            candidate = _read_json(run_dir / "candidate.json")
        except (OSError, KeyError, json.JSONDecodeError):
            continue
        return [
            str(article["article_id"])
            for article in candidate.get("articles", [])
            if str(article.get("article_id") or "").strip()
        ]
    return []


def _seed_pending_translations(
    repo_root: Path, queue_root: Path, state_root: Path, atomic_ledger: bool = False,
    *, publisher_journal: MutationJournal | None = None,
) -> list[str]:
    """獨立交接每個已發布來源；錯誤留 pending，I/O 故障不可偽裝成功。"""
    ledger = _load_ledger(state_root)
    independent = resolve_locale_policy(repo_root) is not None
    seeded_run_ids: list[str] = []
    items = [
        *((item, "i18n-new") for item in ledger["published_runs"]),
        *((item, "i18n-rewrite") for item in ledger["rewrite_released_runs"]),
    ]
    for item, lane in items:
        if item.get("translation_seed_status") not in {None, "pending", "seeded", "not_required"}:
            raise PublishBlocked("translation handoff status is unknown")
        if item.get("publication_mode") == "independent_locales" and item.get("translation_seed_status") != "not_required":
            raise PublishBlocked("independent publication cannot recreate a translation obligation")
        if item.get("translation_seed_status") == "not_required":
            if item.get("translation_seed_policy") != "independent_locales":
                raise PublishBlocked("translation waiver policy is unknown")
            continue
        if independent and item.get("translation_seed_status") != "seeded":
            # 只免除尚未建立的新義務；既有run IDs、錯誤、queue與回件完整保留，照原接點排空。
            item["translation_seed_previous_status"] = item.get("translation_seed_status")
            item["translation_seed_status"] = "not_required"
            item["translation_seed_policy"] = "independent_locales"
            item["translation_seed_waived_at"] = _now()
            (_atomic_write_json if atomic_ledger else _write_json)(_ledger_path(state_root), ledger)
            continue
        if item.get("translation_seed_status") == "seeded":
            continue
        if lane == "i18n-new" and item.get("translation_seed_status") != "pending":
            continue
        item["translation_seed_status"] = "pending"
        errors: list[dict[str, str]] = []
        if not item.get("article_ids"):
            try:
                if lane == "i18n-rewrite":
                    item["article_ids"] = _rewrite_release_article_ids(queue_root, str(item.get("run_id") or ""))
                if not item.get("article_ids"):
                    raise ValueError("translation handoff article ids are missing")
            except (ValueError, KeyError, TypeError) as error:
                errors.append({"error_type": type(error).__name__, "error": str(error)})
        translation_runs: list[dict[str, str]] = []
        for article_id in item.get("article_ids", []):
            try:
                translation_runs.extend(multilingual.enqueue_article_translations(
                    repo_root, queue_root, source_run_id=str(item["run_id"]),
                    article_id=str(article_id), lane=lane,
                    publisher_state_root=state_root, publisher_journal=publisher_journal,
                    **({"atomic_brief": True} if atomic_ledger else {}),
                ))
            except (ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
                errors.append({"article_id": str(article_id), "error_type": type(error).__name__, "error": str(error)})
        item["translation_run_ids"] = list(dict.fromkeys([
            *item.get("translation_run_ids", []), *(run["run_id"] for run in translation_runs),
        ]))
        if errors:
            item["translation_seed_errors"] = errors
        else:
            item["translation_seed_status"] = "seeded"
            item["translation_seeded_at"] = _now()
            item.pop("translation_seed_errors", None)
        # 每個來源分別保存進度，後一筆失敗不得抹掉已完成交接。
        (_atomic_write_json if atomic_ledger else _write_json)(_ledger_path(state_root), ledger)
        seeded_run_ids.extend(run["run_id"] for run in translation_runs)
    return seeded_run_ids


def _translation_seed_evidence(state_root: Path) -> dict[str, Any]:
    ledger = _load_ledger(state_root)
    pending = [item for key in ("published_runs", "rewrite_released_runs") for item in ledger[key]
               if item.get("translation_seed_status") == "pending"]
    waived = [i["run_id"] for key in ("published_runs", "rewrite_released_runs") for i in ledger[key] if i.get("translation_seed_status") == "not_required"]
    return {
        "translation_seed_status": "pending" if pending else "not_required" if waived else "seeded",
        **({"translation_waived_run_ids": waived} if waived else {}),
        "translation_seed_errors": {str(item["run_id"]): item.get("translation_seed_errors", []) for item in pending},
    }


def _sync_web_test_release_fixture(repo_root: Path, *, cache_token: str, articles: list[dict[str, Any]]) -> Path:
    test_path = repo_root / "tests/test_web.py"
    text = test_path.read_text(encoding="utf-8")
    text = re.sub(r'ARTICLE_CACHE_TOKEN = "[^"]+"', f'ARTICLE_CACHE_TOKEN = "{cache_token}"', text, count=1)
    # 母語頁使用自身route；舊中文公開文章契約不混入外語頁。
    groups = {
        "DAILY_PUBLIC_ARTICLE_PATHS": [pipeline._article_route(article) for article in articles
                                       if article.get("locale") not in NATIVE_LOCALES],
        "NATIVE_PUBLIC_ARTICLE_PATHS": [pipeline._article_route(article) for article in articles
                                        if article.get("locale") in NATIVE_LOCALES],
    }
    for name, paths in groups.items():
        if not paths:
            continue
        marker = f"{name} = [\n"
        start = text.index(marker) + len(marker)
        closing = re.search(r"^]\r?$", text[start:], flags=re.MULTILINE)
        if closing is None:
            raise PublishBlocked(f"{name} closing bracket not found")
        end = start + closing.start()
        block = text[start:end]
        for path in paths:
            line = f'    "{path}",\n'
            if line not in block:
                block += line
        text = text[:start] + block + text[end:]
    test_path.write_text(text, encoding="utf-8")
    return test_path


def _sync_web_test_cache_token(repo_root: Path, *, cache_token: str) -> Path:
    pipeline._bump_article_cache_queries(repo_root, cache_token)
    test_path = repo_root / "tests/test_web.py"
    text = test_path.read_text(encoding="utf-8")
    text = re.sub(r'ARTICLE_CACHE_TOKEN = "[^"]+"', f'ARTICLE_CACHE_TOKEN = "{cache_token}"', text, count=1)
    test_path.write_text(text, encoding="utf-8")
    return test_path


def _run_prerender(
    repo_root: Path,
    *,
    required_article_modes: dict[str, str] | None = None,
) -> None:
    command = [*PROJECT_PYTHON_COMMAND, "scripts/prerender_article_shells.py"]
    for article_id, mode in sorted((required_article_modes or {}).items()):
        command.extend(["--required-article-mode", f"{article_id}={mode}"])
    with tempfile.TemporaryDirectory(prefix="agy-prerender-policy-") as temp_dir:
        failure_path = Path(temp_dir) / "failure.json"
        command.extend(["--policy-failure-output", str(failure_path)])
        started_at = time.monotonic()
        try:
            _run_checked(
                repo_root,
                command,
                timeout_seconds=PRERENDER_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as error:
            diagnostic = {
                "command": command,
                "cwd": str(repo_root),
                "elapsed_seconds": time.monotonic() - started_at,
                "timeout_seconds": PRERENDER_TIMEOUT_SECONDS,
                "process_outcome": "timed_out",
            }
            raise PrerenderTimeout(diagnostic) from error
        except subprocess.CalledProcessError as error:
            if not failure_path.is_file():
                raise
            payload = _read_json(failure_path)
            findings = [
                pipeline._policy_finding(
                    str(article_id),
                    str(code),
                    "prerender acceptance required policy finding",
                )
                for article_id in payload.get("article_ids") or []
                for code in payload.get("failure_codes") or []
            ]
            raise PolicyRejected(findings) from error


def _run_feed(repo_root: Path) -> None:
    _run_checked(repo_root, [*PROJECT_PYTHON_COMMAND, "scripts/generate_feed.py"])


def _run_checked(
    repo_root: Path,
    args: list[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> None:
    run_kwargs: dict[str, Any] = {
        "cwd": repo_root,
        "check": True,
        "timeout": timeout_seconds,
    }
    lease_fds, child_env = _runtime_work_child_transport(env)
    if lease_fds:
        run_kwargs["pass_fds"] = lease_fds
        run_kwargs["env"] = child_env
    elif env is not None:
        run_kwargs["env"] = child_env
    subprocess.run(args, **run_kwargs)


_RELEASE_TEST_ENV_PREFIXES = ("PANTHEON_RUNTIME_",)
_RELEASE_TEST_ENV_KEYS = {
    "PANTHEON_FORMAL_RUNTIME",
    "AGY_GEMINI_MODEL_ROUTE_CONFIG",
    "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST",
    "AGY_WRITER_MODEL",
    "AGY_REVIEWER_MODEL",
}


def _release_test_child_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key in _RELEASE_TEST_ENV_KEYS or any(
            key.startswith(prefix) for prefix in _RELEASE_TEST_ENV_PREFIXES
        ):
            env.pop(key, None)
    return _ReleaseTestChildEnvironment(env)


def _run_release_tests(repo_root: Path) -> None:
    """先跑快速結構檢查，通過後才進完整 release gate。"""
    child_env = _release_test_child_env()
    _run_checked(repo_root, PREFLIGHT_TEST_COMMAND, env=child_env)
    _run_checked(repo_root, TEST_COMMAND, env=child_env)


def _revalidate_selected_run_state(
    state_root: Path, ready: list[tuple], phase: str, *, check_unresolved: bool = True,
) -> None:
    """只重驗本輪 run 的既有 lifecycle；無關 lane 更新不得使候選失效。"""
    if check_unresolved:
        _assert_no_unresolved_push(state_root)
    ledger = _load_ledger(state_root)
    # rewrite 與 selector 一致，只忽略歷史 create-only 誤標；其他 lane 不放寬。
    quarantined = (
        _rewrite_quarantined_run_ids(ledger)
        if phase == "rewrite"
        else {str(item.get("run_id")) for item in ledger["quarantined_runs"]}
    )
    for item in ready:
        state = item[0]
        run_id = str(state["run_id"])
        candidate = item[2] if phase == "translation" else item[1]
        if run_id in quarantined or not _retry_eligible(state_root, phase, run_id):
            raise PublishBlocked("selected run is no longer eligible")
        rejection = _policy_rejection_path(state_root, phase, run_id)
        if rejection.is_file():
            payload = _read_json(rejection)
            if payload.get("terminal") is True and payload.get("input_hash") == hashlib.sha256(pipeline.compact_json_bytes(candidate)).hexdigest():
                raise PublishBlocked("selected run has a terminal policy rejection")
        if phase == "create":
            if _ledger_run_lifecycle(ledger, run_id=run_id, article_ids=sorted(str(article["id"]) for article in candidate["articles"])) is not None:
                raise PublishBlocked("selected run lifecycle changed before commit")
        elif phase == "rewrite":
            if run_id in {str(entry.get("run_id")) for entry in ledger["rewrite_released_runs"]}:
                raise PublishBlocked("selected rewrite run was already released")
        else:
            if run_id in {str(entry.get("run_id")) for entry in ledger["translation_published_runs"]}:
                raise PublishBlocked("selected translation run was already published")
            if run_id in {str(entry.get("run_id")) for entry in ledger["translation_deferred_runs"]}:
                stage = state.get("_approved_revision_stage") or {}
                if not ((stage.get("terminal_owner") or {}).get("kind") == "native_approved_attempt"
                        and multilingual._duplicate_existing_deferral(ledger, run_id, stage.get("public_replacement"))):
                    raise PublishBlocked("selected translation run was deferred")


def _freeze_publish_revalidation(
    repo_root: Path, queue_root: Path, state_root: Path,
    ready: list[tuple], base_sha: str, phase: str, git: GitRunner,
    *, journal: MutationJournal | None = None,
    exact_run_ids: frozenset[str] | None = None,
) -> Callable[[], None]:
    """凍結輸入；exact apply 前與最後 mutation 拿鎖後均核對身份。"""
    exact_identity = (_exact_article_identity(ready, phase, exact_run_ids)
                      if exact_run_ids is not None else None)
    applied_operations = 0
    authority = _TRANSACTION_RUNTIME_AUTHORITY.get()
    actor = authority[0] if authority is not None else repo_root
    actor_head = git(actor, ["rev-parse", "HEAD"], None)
    actor_runtime = runtime_manifest_digest(actor) if authority is not None else None
    runtime_receipt = _validate_formal_runtime(repo_root, queue_root, state_root)
    selected = frozenset(str(item[0]["run_id"]) for item in ready)
    state_paths = _selected_run_files(queue_root, state_root, phase, selected)
    if len(state_paths) != len(ready):
        raise PublishBlocked("candidate identity is not uniquely selected")
    expected = {str(item[0]["run_id"]): item for item in ready}
    frozen: dict[Path, str] = {}
    staged_inputs: dict[Path, dict[str, Any]] = {}
    input_checks: dict[str, Callable[[], None]] = {}

    def ledger_projection(item: tuple) -> dict[str, list[dict[str, Any]]]:
        # 只比對本 run／舊 owner／該 locale，允許無關 lane 合併 ledger。
        stage = item[0].get("_approved_revision_stage") or {}
        replacement = stage.get("public_replacement") or {}
        owners = {str(item[0]["run_id"])}
        identity = None
        if replacement:
            owners.add(str(replacement["old_run_id"]))
            identity = (str(replacement["source_article_id"]), str(replacement["locale"]))
        return {key: [entry for entry in entries if
                     str(entry.get("run_id")) in owners
                     or str(entry.get("replaces_run_id")) in owners
                     or (identity is not None and (str(entry.get("article_id")), str(entry.get("locale"))) == identity)]
                for key, entries in _load_ledger(state_root).items() if isinstance(entries, list)}

    for state_path in state_paths:
        state = _read_json(state_path)
        item = expected[str(state["run_id"])]
        run_dir = Path(str(state["run_dir"]))
        if phase == "create":
            _validated_create_publication_input(repo_root, state, item[1])
        candidate_path = Path(str((state.get("result") or {}).get("candidate") or run_dir / "candidate.json"))
        if phase == "translation":
            selected_state, brief, candidate, review = item
            selected_state = {key: value for key, value in selected_state.items() if key != "_approved_revision_stage"}
            payloads = [(state_path, selected_state), (run_dir / "brief.json", brief)]
            stage = item[0].get("_approved_revision_stage")
            if isinstance(stage, dict):
                loaded = multilingual.load_approved_edited_candidate_stage(run_dir)
                if (loaded["candidate"] != candidate or loaded["review"] != review
                        or loaded["receipt_sha256"] != stage["receipt_sha256"]):
                    raise PublishBlocked("translation candidate stage identity drifted before build")
                staged_inputs[run_dir] = loaded
            else:
                payloads.extend([(candidate_path, candidate), (run_dir / "review.json", review)])
        else:
            payloads = [(state_path, item[0]), (candidate_path, item[1]), (run_dir / "review.json", item[2])]
            if phase == "rewrite":
                payloads.append((run_dir / "brief.json", item[3]))
        for path, payload in payloads:
            body = path.read_bytes()
            if json.loads(body) != payload:
                raise PublishBlocked("candidate identity drifted before build")
            frozen[path] = hashlib.sha256(body).hexdigest()
        run_id = str(state["run_id"])
        hashes = {path: frozen[path] for path, _payload in payloads}
        # New brief 不參與套用，但換代後舊失敗也不能污染新輸入。
        for optional_path in (run_dir / "brief.json", run_dir / "editorial-staging/current.json"):
            if optional_path not in hashes:
                hashes[optional_path] = _file_sha256(optional_path) if optional_path.is_file() else None
        staged = staged_inputs.get(run_dir)
        projection = ledger_projection(item) if staged is not None else None

        def check_input(run_id=run_id, state_path=state_path, hashes=hashes,
                        run_dir=run_dir, staged=staged, projection=projection, item=item):
            if _selected_run_files(queue_root, state_root, phase, frozenset({run_id})) != [state_path]:
                raise PublishBlocked("candidate identity selection drifted")
            if any((path.exists() if digest is None else not path.is_file() or _file_sha256(path) != digest)
                   for path, digest in hashes.items()):
                raise PublishBlocked("candidate input authority drifted")
            if phase == "create":
                _validated_create_publication_input(repo_root, item[0], item[1])
            if staged is not None and (multilingual.load_approved_edited_candidate_stage(run_dir) != staged
                                       or ledger_projection(item) != projection):
                raise PublishBlocked("translation stage or replacement ownership drifted")

        input_checks[run_id] = check_input
    if journal is not None:
        journal.input_revalidations = input_checks

    def check_exact_inputs() -> None:
        if exact_run_ids is None:
            return
        _exact_publish_lane(queue_root, state_root, exact_run_ids, 1, phase)
        if _exact_article_identity(ready, phase, exact_run_ids) != exact_identity:
            raise PublishBlocked("exact canary article operation drifted")
        _revalidate_selected_run_state(state_root, ready, phase)
        for check_input in input_checks.values():
            check_input()

    def before_article_apply() -> None:
        nonlocal applied_operations
        check_exact_inputs()
        if applied_operations != 0:
            raise PublishBlocked("exact canary article operation already consumed")
        applied_operations += 1

    if exact_run_ids is not None:
        if journal is None:
            raise PublishBlocked("exact canary requires mutation journal")
        journal.article_apply_guard = before_article_apply

    def revalidate() -> None:
        check_exact_inputs()
        if exact_run_ids is not None and applied_operations != 1:
            raise PublishBlocked("exact canary commit requires one article operation")
        _revalidate_selected_run_state(state_root, ready, phase)
        for check_input in input_checks.values():
            check_input()
        if _validate_formal_runtime(repo_root, queue_root, state_root) != runtime_receipt:
            raise PublishBlocked("publisher actor/runtime identity drifted before commit")
        if git(actor, ["rev-parse", "HEAD"], None) != actor_head:
            raise PublishBlocked("publisher actor HEAD drifted before commit")
        if authority is not None:
            if not _repo_clean(actor, git) or runtime_manifest_digest(actor) != actor_runtime:
                raise PublishBlocked("publisher actor/runtime identity drifted before commit")
            _assert_transaction_runtime_matches(*authority)
        git(repo_root, ["fetch", "origin", "main"], None)
        if (git(repo_root, ["rev-parse", "origin/main"], None) != base_sha
                or git(repo_root, ["rev-parse", "HEAD"], None) != base_sha):
            raise PublishBlocked("publisher origin/main or transaction HEAD drifted before commit")
        if _selected_run_files(queue_root, state_root, phase, selected) != state_paths:
            raise PublishBlocked("candidate identity selection drifted before commit")
        for path, digest in frozen.items():
            if not path.is_file() or _file_sha256(path) != digest:
                raise PublishBlocked("candidate identity drifted before commit")
        for run_dir, staged in staged_inputs.items():
            if multilingual.load_approved_edited_candidate_stage(run_dir) != staged:
                raise PublishBlocked("translation candidate stage identity drifted before commit")

    return revalidate


def _stage_commit_tag_push(
    repo_root: Path,
    version: str,
    git: GitRunner = run_git,
    *,
    namespace_plan: ReleaseNamespacePlan,
    push: bool,
    release_gate: bool,
    message: str | None = None,
    extra_add_paths: list[str] | None = None,
    outcome_evidence_dir: Path | None = None,
    state_root: Path | None = None,
    phase: str | None = None,
    run_ids: list[str] | None = None,
    checked_runner: Callable[[Path, list[str]], None] | None = None,
    prepared_context: dict[str, Any] | None = None,
    revalidate: Callable[[], None] | None = None,
    mutation_journal: MutationJournal | None = None,
    before_push: Callable[[], None] | None = None,
    publication_mode: str | None = None,
) -> str:
    with _publisher_writer_scope(repo_root, state_root, git, mutation_journal):
        if revalidate is not None:
            revalidate()
        if namespace_plan.selected_version != version:
            raise PublishBlocked("release version differs from frozen namespace plan")
        _revalidate_release_namespace_plan(repo_root, namespace_plan, git)
        if mutation_journal is not None:
            mutation_journal.flush_approvals()
            mutation_journal.flush_deferred()
        release_plan = release_git_plan(version)
        run_checked = checked_runner or _run_checked
        if push:
            run_checked(repo_root, [*PROJECT_PYTHON_COMMAND, "scripts/verify_host_canonical.py"])
        git(repo_root, ["add", "app/web", "tests/test_web.py", "pyproject.toml", "package.json", "CHANGELOG.md"], None)
        if extra_add_paths:
            git(repo_root, ["add", *extra_add_paths], None)
        git(repo_root, ["commit", "-m", message or f"chore(content): publish Gemini approved articles v{version}"], None)
        if mutation_journal is not None:
            mutation_journal.commit_sha = git(repo_root, ["rev-parse", "HEAD"], None)
        git(repo_root, release_plan["tag"], None)
        if mutation_journal is not None:
            mutation_journal.created_tags[namespace_plan.selected_tag] = git(
                repo_root, ["rev-parse", f"refs/tags/{namespace_plan.selected_tag}"], None
            )
        commit_sha = git(repo_root, ["rev-parse", "HEAD"], None)
        if release_gate:
            run_checked(
                repo_root,
                [
                    *PROJECT_PYTHON_COMMAND,
                    "scripts/check_release_record.py",
                    "--base-ref",
                    "origin/main",
                    "--require-head-tag",
                ],
            )
        if before_push is not None:
            before_push()
        if prepared_context is not None and push:
            context_keys = set("stage_receipt_sha256 approved_candidate_file_sha256 approved_article_sha256 approved_review_file_sha256 formal_review_result_sha256 formal_job_id formal_request_sha256 replacement_of replacement_reason record_before_sha256 record_after_sha256 module_before_sha256 module_after_sha256 manifest_sha256 base_sha expected_remote_main_before publication_plan_digest ledger_path publish_evidence_path recorded_at".split())
            if state_root is None or phase != "translation" or len(run_ids or []) != 1 or set(prepared_context) != context_keys:
                raise PublishBlocked("prepared translation context is invalid")
            prepared = {
                "schema_version": SCHEMA_VERSION, "status": "PUSH_PREPARED", "phase": "translation",
                "run_id": run_ids[0], **prepared_context, "target_commit_sha": commit_sha,
                "version": version, "target_tag": f"v{version}", "expected_remote_tag_before": None,
            }
            _atomic_write_json(_unresolved_push_path(state_root), prepared)
        handoff_control = push and state_root is not None and phase in {"create", "rewrite"}
        if handoff_control:
            if not run_ids or outcome_evidence_dir is None:
                raise PublishBlocked("published handoff control context is incomplete")
            control_path = _unresolved_push_path(state_root)
            control_payload = {
                "schema_version": SCHEMA_VERSION, "status": "PUSH_OUTCOME_UNKNOWN",
                "phase": phase, "candidate_sha": commit_sha, "version": version,
                "run_ids": list(run_ids), "recorded_at": _now(),
                "publish_evidence": str(outcome_evidence_dir / ("publish-evidence.json" if phase == "create" else "rewrite-evidence.json")),
            }
            if publication_mode is not None:
                if publication_mode != "independent_locales":
                    raise PublishBlocked("publication mode is invalid")
                control_payload["publication_mode"] = publication_mode
            try:
                _atomic_write_json(control_path, control_payload)
            except Exception:
                if mutation_journal is not None and len(run_ids) > 1:
                    mutation_journal.prepush_control_write_failed = True
                raise
        if push:
            try:
                git(repo_root, release_plan["push"], None)
            except Exception as push_error:
                git(repo_root, ["fetch", "origin", "main"], None)
                remote_main = git(repo_root, ["rev-parse", "origin/main"], None)
                remote_tags = git(
                    repo_root,
                    ["ls-remote", "origin", f"refs/tags/v{version}", f"refs/tags/v{version}^{{}}"],
                    None,
                )
                tag_lines = [line.split() for line in remote_tags.splitlines() if line.strip()]
                remote_tag = ""
                reconcile_ref = f"refs/agy-publisher-reconcile/v{version}"
                if tag_lines:
                    try:
                        git(
                            repo_root,
                            ["fetch", "--force", "origin", f"refs/tags/v{version}:{reconcile_ref}"],
                            None,
                        )
                        remote_tag = git(repo_root, ["rev-parse", f"{reconcile_ref}^{{}}"], None)
                    finally:
                        git(repo_root, ["update-ref", "-d", reconcile_ref], None)
                if remote_main == commit_sha and remote_tag == commit_sha:
                    return commit_sha
                if prepared_context is not None:
                    evidence_dir = outcome_evidence_dir or repo_root / ".git"
                    evidence_path = evidence_dir / "push-outcome-unknown.json"
                    _atomic_write_json(evidence_path, {
                        "schema_version": SCHEMA_VERSION, "status": "PUSH_OUTCOME_UNKNOWN",
                        "version": version, "candidate_sha": commit_sha, "remote_main": remote_main,
                        "remote_tag": remote_tag or None, "error_type": type(push_error).__name__,
                        "error": str(push_error), "recorded_at": _now(),
                    })
                    raise PushOutcomeUnknown(f"prepared atomic push requires reconciliation; evidence: {evidence_path}") from push_error
                if remote_main != commit_sha and not remote_tag:
                    if handoff_control:
                        _unresolved_push_path(state_root).unlink()
                    raise push_error
                evidence_dir = outcome_evidence_dir or repo_root / ".git"
                evidence_path = evidence_dir / "push-outcome-unknown.json"
                outcome = {
                    "schema_version": SCHEMA_VERSION,
                    "status": "PUSH_OUTCOME_UNKNOWN",
                    "version": version,
                    "candidate_sha": commit_sha,
                    "remote_main": remote_main,
                    "remote_tag": remote_tag or None,
                    "remote_tag_lines": remote_tags.splitlines(),
                    "error_type": type(push_error).__name__,
                    "error": str(push_error),
                    "recorded_at": _now(),
                }
                if state_root is not None:
                    if phase not in {"create", "rewrite", "translation"} or not run_ids:
                        raise PublishBlocked("push control context is incomplete") from push_error
                    evidence_name = {
                        "create": "publish-evidence.json",
                        "rewrite": "rewrite-evidence.json",
                        "translation": "translation-evidence.json",
                    }[phase]
                    _atomic_write_json(
                        _unresolved_push_path(state_root),
                        {
                            **outcome,
                            "phase": phase,
                            **({"publication_mode": publication_mode} if publication_mode is not None else {}),
                            "run_ids": list(run_ids),
                            "outcome_evidence": str(evidence_path),
                            "publish_evidence": str(evidence_dir / evidence_name),
                        },
                    )
                _atomic_write_json(evidence_path, outcome)
                raise PushOutcomeUnknown(f"atomic push outcome is inconsistent; evidence: {evidence_path}") from push_error
        return commit_sha


def _rewrite_identity_for_inventory_item(item: dict[str, Any]) -> dict[str, str]:
    record = item["record"]
    return {
        "id": str(record["id"]),
        "product": str(record["product"]),
        "category": str(record["articleCategory"]),
        "serial": str(record["serial"]),
        "slug": str(record["urlSlug"]),
        "primaryKeyword": str(record["primaryKeyword"]),
        "title": str(record["title"]),
    }


def _assert_rewrite_source_matches(
    repo_root: Path,
    candidates: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    inventory = pipeline._existing_rewrite_inventory(repo_root)
    for candidate in candidates:
        for article in candidate["articles"]:
            article_id = str(article["article_id"])
            current = inventory.get(article_id)
            if current is None:
                raise PublishBlocked(f"rewrite source article no longer exists: {article_id}")
            record = current.get("record")
            if not isinstance(record, dict):
                raise PublishBlocked(f"rewrite source record is missing: {article_id}")
            body_slug = record.get("slug")
            if not isinstance(body_slug, str) or not body_slug.strip():
                raise PublishBlocked(f"rewrite source body slug is missing: {article_id}")
            if article["identity"] != _rewrite_identity_for_inventory_item(current):
                raise PublishBlocked(f"rewrite identity drift for {article_id}")
            actual_hash = pipeline.body_sha256(current["currentBody"])
            approved_hash = pipeline.body_sha256(article["bodySections"])
            if actual_hash not in {str(article["current_body_sha256"]), approved_hash}:
                raise PublishBlocked(f"rewrite body drift for {article_id}")
    return inventory


def _update_rewrite_body_override_lookup(meta_path: Path, export_name: str) -> None:
    text = meta_path.read_text(encoding="utf-8")
    pattern = re.compile(r"(?m)^(\s*const customBody = )(.+?);$")
    match = pattern.search(text)
    if not match:
        raise PublishBlocked("article-meta customBody lookup marker not found")
    expression = match.group(2)
    token = f"{export_name}[article.slug]"
    if token in expression:
        return
    updated_expression = f"{token} || {expression}"
    text = text[: match.start(2)] + updated_expression + text[match.end(2) :]
    meta_path.write_text(text, encoding="utf-8")


def _update_rewrite_policy_override_lookup(registry_path: Path, export_name: str) -> None:
    text = registry_path.read_text(encoding="utf-8")
    pattern = re.compile(r"(?m)^(\s*const customPolicy = )(.+?);$")
    match = pattern.search(text)
    if not match:
        raise PublishBlocked("article registry customPolicy lookup marker not found")
    expression = match.group(2)
    token = f"{export_name}[article.id]"
    if token in expression:
        return
    updated_expression = f"{token} || {expression}"
    text = text[: match.start(2)] + updated_expression + text[match.end(2) :]
    registry_path.write_text(text, encoding="utf-8")


def _next_rewrite_release_id(repo_root: Path, release_day: date | None = None) -> str:
    """配置當日尚未使用的 rewrite release ID，避免服務重啟後覆寫舊模組。"""
    day_token = (release_day or date.today()).strftime("%Y%m%d")
    pattern = re.compile(
        rf"^article-rewrite-agy-rewrite-{day_token}-(\d+)\.js$"
    )
    sequences = [
        int(match.group(1))
        for path in (repo_root / "app/web/static").glob(
            f"article-rewrite-agy-rewrite-{day_token}-*.js"
        )
        if (match := pattern.fullmatch(path.name))
    ]
    return f"agy-rewrite-{day_token}-{max(sequences, default=0) + 1:02d}"


def _rewrite_release_module(release_id: str, candidates: list[dict[str, Any]], inventory: dict[str, Any]) -> str:
    """重用實際發布的 module 契約，以完整 payload 比對既有 commit。"""
    _, identifier = pipeline._safe_identifier(release_id)
    export_name = f"AGY_{identifier}_REWRITE_BODY_OVERRIDES"
    policy_export_name = f"AGY_{identifier}_REWRITE_POLICY_OVERRIDES"
    bodies: dict[str, list[dict[str, Any]]] = {}
    policies: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        for article in candidate["articles"]:
            article_id = str(article["article_id"])
            slug = str(inventory[article_id]["record"]["slug"])
            if slug in bodies:
                raise PublishBlocked(f"duplicate rewrite slug in release batch: {slug}")
            bodies[slug] = article["bodySections"]
            policies[article_id] = {
                "updated": article["publicationPolicy"]["modified"],
                "publicationPolicy": article["publicationPolicy"],
            }
    return (
        f"export const {export_name} = {json.dumps(bodies, ensure_ascii=False, indent=2)};\n\n"
        f"export const {policy_export_name} = {json.dumps(policies, ensure_ascii=False, indent=2)};\n"
    )


def apply_rewrite_release(repo_root: Path, release_id: str, candidates: list[dict[str, Any]]) -> list[Path]:
    if not candidates:
        return []
    inventory = _assert_rewrite_source_matches(repo_root, candidates)
    reference_articles = pipeline.load_publication_reference_corpus(repo_root)
    for candidate in candidates:
        for article in candidate["articles"]:
            policy_article = {
                **article["identity"],
                "id": article["article_id"],
                "current_body_sha256": article["current_body_sha256"],
                "bodySections": article["bodySections"],
                "publicationPolicy": article["publicationPolicy"],
            }
            findings = pipeline.required_policy_findings(
                pipeline.article_publication_policy_findings(
                    policy_article,
                    mode="rewrite_existing_body",
                    reference_articles=reference_articles,
                )
            )
            if findings:
                raise PublishBlocked(
                    f"policy v2 rewrite apply blocked {article['article_id']}: "
                    f"{','.join(sorted({finding['code'] for finding in findings}))}"
                )
    file_slug, identifier = pipeline._safe_identifier(release_id)
    export_name = f"AGY_{identifier}_REWRITE_BODY_OVERRIDES"
    policy_export_name = f"AGY_{identifier}_REWRITE_POLICY_OVERRIDES"
    module = repo_root / "app/web/static" / f"article-rewrite-{file_slug}.js"
    if module.exists():
        raise PublishBlocked(f"rewrite release id already exists: {release_id}")
    module.write_text(_rewrite_release_module(release_id, candidates, inventory), encoding="utf-8")
    meta_path = repo_root / "app/web/static/article-meta.js"
    import_line = f'import {{ {export_name} }} from "./{module.name}?v={release_id}";\n'
    meta = meta_path.read_text(encoding="utf-8")
    meta = pipeline._insert_once(meta, "const ARTICLE_BODY_LIBRARY = {", import_line + "\n")
    meta_path.write_text(meta, encoding="utf-8")
    _update_rewrite_body_override_lookup(meta_path, export_name)
    registry_path = repo_root / "app/web/static/article-registry.js"
    registry_import = (
        f'import {{ {policy_export_name} }} from "./{module.name}?v={release_id}";\n'
    )
    registry = registry_path.read_text(encoding="utf-8")
    registry = pipeline._insert_once(
        registry,
        "export const ARTICLE_REGISTRY = [",
        registry_import + "\n",
    )
    registry_path.write_text(registry, encoding="utf-8")
    _update_rewrite_policy_override_lookup(registry_path, policy_export_name)
    changed = [module, meta_path, registry_path]
    hub_updated_date = max(
        str(article["publicationPolicy"]["modified"])
        for candidate in candidates
        for article in candidate["articles"]
    )
    changed.extend(
        pipeline._bump_article_cache_queries(
            repo_root,
            release_id,
            hub_updated_date=hub_updated_date,
        )
    )
    return changed


def _create_publish_work_lease(operation):
    """只有本次已驗 SH 內、同一交易及單一 run 可重用外層租約。"""
    ordinary = formal_runtime.with_runtime_work_lease(operation)

    @functools.wraps(operation)
    def guarded(repo_root, queue_root, state_root, **options):
        stopped = _STOPPED_EXACT.get()
        if stopped is None:
            return ordinary(repo_root, queue_root, state_root, **options)
        if (_TRANSACTION_RUNTIME_AUTHORITY.get() != (stopped.actor, repo_root)
                or (queue_root, state_root) != (stopped.queue, stopped.state)
                or _normalize_exact_run_ids(options.get("exact_run_ids")) != {stopped.run_id}
                or options.get("max_runs") != 1 or options.get("dry_run") is not False
                or not all(options.get(key) is True for key in ("push", "run_tests", "release_gate"))):
            raise PublishBlocked("停止交接的巢狀交易與 exact 契約不符")
        # 原 recoverable wrapper 的第一步會在同一 SH 重驗證據、actor 與 roots。
        return operation(repo_root, queue_root, state_root, **options)
    return guarded


@_create_publish_work_lease
@_recoverable_publish("create", "published")
def publish_ready_runs(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    max_runs: int = DEFAULT_MAX_RUNS,
    dry_run: bool = False,
    push: bool = False,
    run_tests: bool = True,
    release_gate: bool = True,
    git: GitRunner = run_git,
    _transaction_base_sha: str | None = None,
    _mutation_journal: MutationJournal | None = None,
    exact_run_ids: Iterable[str] | None = None,
    seed_translations: bool = True,
    batch_day: str | None = None,
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> dict[str, Any]:
    policy = resolve_locale_policy(repo_root, daily_total=daily_total, enabled_locales=enabled_locales)
    if policy is not None:
        daily_total, enabled_locales = policy["daily_total"], policy["enabled_locales"]
        seed_translations = False
    if daily_total is not None or enabled_locales is not None:
        if daily_total is None or enabled_locales is None:
            raise PublishBlocked("locale quota requires explicit total and enabled locales")
        enabled_locales = tuple(enabled_locales)
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    if batch_day is not None and (
        not 2 <= max_runs <= 10 or selected_run_ids is not None
        or not push or not run_tests or not release_gate or not seed_translations
    ):
        raise PublishBlocked("batch NEW contract requires 2..10 runs, push, full gates and translation seed")
    _exact_publish_lane(queue_root, state_root, selected_run_ids, max_runs, "create")
    state_root.mkdir(parents=True, exist_ok=True)
    journal = _mutation_journal or MutationJournal(repo_root, git)
    with journal.state_scope(state_root) as admitted:
        if not admitted:
            return {"schema_version": SCHEMA_VERSION, "status": "busy", "published": 0}
        if batch_day is not None:
            _batch_new_guard(queue_root, state_root, batch_day, max_runs)
        base_sha = _transaction_base_sha or _assert_clean_origin_head(repo_root, git)
        recovered_translation_runs = (
            []
            if batch_day is not None or dry_run or selected_run_ids is not None or not seed_translations
            else _seed_pending_translations(repo_root, queue_root, state_root, max_runs > 1, publisher_journal=journal)
        )
        ready = collect_ready_runs(
            queue_root,
            state_root,
            limit=max_runs,
            repo_root=repo_root,
            exact_run_ids=selected_run_ids,
        )
        if selected_run_ids is not None:
            _exact_article_identity(ready, "create", selected_run_ids)
        if batch_day is not None:
            if len(ready) != max_runs or any(len(candidate["articles"]) != 1 for _, candidate, _ in ready):
                raise PublishBlocked("batch NEW requires exactly the requested ready single-article runs")
            _batch_new_guard(queue_root, state_root, batch_day, len(ready))
        if not ready:
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "idle",
                "published": 0,
                "base_sha": base_sha,
                "seeded_translation_runs": recovered_translation_runs,
            }
        if policy is None and any(state.get("publication_mode") == "independent_locales" for state, _, _ in ready):
            raise PublishBlocked("independent registered work requires its locale quota configuration")
        run_ids = [str(state["run_id"]) for state, _, _ in ready]
        namespace_plan = plan_release_namespace(repo_root, git)
        journal.select_runs(run_ids)
        quota_slots = [(article.get("locale", "zh-TW"), article["id"])
                       for _, candidate, _ in ready for article in candidate["articles"]]
        if daily_total is not None:
            try:
                if resolve_locale_policy(repo_root) is not None:
                    for state, _, _ in ready:
                        assert_locale_dispatch(repo_root, queue_root, state_root, state, publisher_journal=journal)
                assert_locale_quota(journal, queue_root, state_root, quota_slots,
                    daily_total=daily_total, enabled_locales=enabled_locales, publishing=True)
            except LocaleQuotaFull:
                return {"schema_version": SCHEMA_VERSION, "status": "daily_limit", "published": 0}
        if dry_run:
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "dry-run",
                "published": 0,
                "ready_runs": run_ids,
                "base_sha": base_sha,
                "release_plan": namespace_plan.receipt(),
            }
        if len(ready) > 1 and not push:
            raise PublishBlocked("batch publish requires push")

        journal.selected_inputs = ready
        revalidate = _freeze_publish_revalidation(
            repo_root, queue_root, state_root, ready, base_sha, "create", git, journal=journal, exact_run_ids=selected_run_ids
        )
        if batch_day is not None:
            frozen_revalidate = revalidate
            def revalidate() -> None:
                frozen_revalidate()
                _batch_new_guard(queue_root, state_root, batch_day, len(ready))
        if daily_total is not None:
            quota_revalidate = revalidate
            def revalidate() -> None:
                quota_revalidate()
                assert_locale_quota(journal, queue_root, state_root, quota_slots,
                    daily_total=daily_total, enabled_locales=enabled_locales, publishing=True)
        journal.prepare()
        journal.begin()
        changed: list[str] = []
        approved_articles: list[dict[str, Any]] = []
        cache_token = ""
        for state, candidate, review in ready:
            decisions = {str(item["id"]): "APPROVE" for item in candidate["articles"]}
            approval = pipeline.build_approval(str(candidate["run_id"]), candidate["articles"], review, decisions, PUBLISHER_ID)
            run_dir = Path(str(state["run_dir"]))
            journal.write_approval(run_dir / "approval.json", approval)
            applied_paths = journal.capture_article_apply(
                lambda: pipeline.apply_approved_candidates(
                    repo_root,
                    str(candidate["run_id"]),
                    candidate["articles"],
                    review,
                    approval,
                )
            )
            changed.extend(str(path.relative_to(repo_root)) for path in applied_paths)
            approved_articles.extend(candidate["articles"])
            cache_token = f"agy-{pipeline._safe_identifier(str(candidate['run_id']))[0]}"

        version = journal.capture(
            lambda: _bump_patch_version(repo_root, namespace_plan)
        )
        evidence_dir = state_root / "evidence" / f"publish-{version}"
        if not journal.isolated:
            evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_rel = evidence_dir.relative_to(repo_root).as_posix() if evidence_dir.is_relative_to(repo_root) else str(evidence_dir)
        article_count = _public_article_count(repo_root)
        fixture_path = journal.capture(
            lambda: _sync_web_test_release_fixture(
                repo_root,
                cache_token=cache_token,
                articles=approved_articles,
            )
        )
        changed.append(str(fixture_path.relative_to(repo_root)))
        journal.capture(
            lambda: _run_prerender(
                repo_root,
                required_article_modes={
                    pipeline._article_route(article): "create"
                    for article in approved_articles
                },
            )
        )
        journal.capture(lambda: _run_feed(repo_root))
        journal.capture(
            lambda: _prepend_changelog(
                repo_root,
                version=version,
                article_count=article_count,
                run_ids=run_ids,
                evidence_path=evidence_rel,
            )
        )
        if run_tests:
            _run_release_tests(repo_root)
        commit_sha = _stage_commit_tag_push(
            repo_root,
            version,
            git,
            namespace_plan=namespace_plan,
            revalidate=revalidate,
            mutation_journal=journal,
            push=push,
            release_gate=release_gate,
            outcome_evidence_dir=evidence_dir,
            state_root=state_root,
            phase="create",
            run_ids=run_ids,
            **({"publication_mode": "independent_locales"} if policy is not None else {}),
            before_push=(
                (lambda: _batch_new_guard(queue_root, state_root, batch_day, len(ready)))
                if batch_day is not None else None
            ),
        )
        ledger = _load_ledger(state_root)
        entries, evidence = _publication_records(
            "create", [candidate for _, candidate, _ in ready], version=version,
            commit_sha=commit_sha, base_sha=base_sha, changed=changed,
            article_count=article_count, published_at=_now(), pushed=push,
            create_inputs={state["run_id"]: state["create_input"] for state, _, _ in ready if "create_input" in state},
            **({"independent_run_ids": run_ids} if policy is not None else {}),
        )
        write_handoff_json = _atomic_write_json if len(ready) > 1 else _write_json
        ledger["published_runs"].extend(entries)
        write_handoff_json(_ledger_path(state_root), ledger)
        seeded_translation_runs = (
            []
            if selected_run_ids is not None or not seed_translations
            else [
                *recovered_translation_runs,
                *_seed_pending_translations(repo_root, queue_root, state_root, len(ready) > 1, publisher_journal=journal),
            ]
        )
        evidence["seeded_translation_runs"] = seeded_translation_runs
        evidence.update(_translation_seed_evidence(state_root))
        write_handoff_json(evidence_dir / "publish-evidence.json", evidence)
        if push:
            _unresolved_push_path(state_root).unlink(missing_ok=True)
        return evidence


@formal_runtime.with_runtime_work_lease
@_recoverable_publish("rewrite", "rewritten")
def publish_ready_rewrite_runs(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    max_runs: int = DEFAULT_MAX_RUNS,
    dry_run: bool = False,
    push: bool = False,
    run_tests: bool = True,
    release_gate: bool = True,
    git: GitRunner = run_git,
    _transaction_base_sha: str | None = None,
    _mutation_journal: MutationJournal | None = None,
    exact_run_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    policy = resolve_locale_policy(repo_root)
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    _exact_publish_lane(queue_root, state_root, selected_run_ids, max_runs, "rewrite")
    state_root.mkdir(parents=True, exist_ok=True)
    journal = _mutation_journal or MutationJournal(repo_root, git)
    with journal.state_scope(state_root) as admitted:
        if not admitted:
            return {"schema_version": SCHEMA_VERSION, "status": "busy", "rewritten": 0}
        base_sha = _transaction_base_sha or _assert_clean_origin_head(repo_root, git)
        legacy_records = legacy_article_records(repo_root)
        allowed_article_ids = {str(record["id"]) for record in legacy_records}
        backlog_summary = summarize_legacy_rewrite_backlog(
            queue_root,
            state_root,
            allowed_article_ids=allowed_article_ids,
            legacy_records=legacy_records,
        )
        ready = collect_ready_rewrite_runs(
            queue_root,
            state_root,
            limit=max_runs,
            allowed_article_ids=allowed_article_ids,
            repo_root=repo_root,
            exact_run_ids=selected_run_ids,
        )
        ready = _filter_rewrite_runs_with_current_sources(repo_root, state_root, ready, quarantine=not dry_run)
        if selected_run_ids is not None:
            _exact_article_identity(ready, "rewrite", selected_run_ids)
        if not ready:
            backlog_summary = summarize_legacy_rewrite_backlog(
                queue_root,
                state_root,
                allowed_article_ids=allowed_article_ids,
                legacy_records=legacy_records,
            )
            status = "idle_rejects_only" if backlog_summary["repair_rejects_allowed"] else "idle"
            return {
                "schema_version": SCHEMA_VERSION,
                "status": status,
                "rewritten": 0,
                "base_sha": base_sha,
                "legacy_cutoff_count": LEGACY_ARTICLE_COUNT_CUTOFF,
                "legacy_rewrite_backlog": backlog_summary,
            }
        run_ids = [str(state["run_id"]) for state, _, _, _ in ready]
        candidates = [candidate for _, candidate, _, _ in ready]
        article_ids = [str(article["article_id"]) for candidate in candidates for article in candidate["articles"]]
        namespace_plan = plan_release_namespace(repo_root, git)
        journal.select_runs(run_ids)

        quota_slots = [] if policy is None else [(a.get("locale", "zh-TW"), a["article_id"])
                       for candidate in candidates for a in candidate["articles"]]
        if policy is not None:
            try:
                assert_locale_quota(journal, queue_root, state_root, quota_slots,
                    **policy, publishing=True, existing_release=True)
            except LocaleQuotaFull as error:
                return {"schema_version": SCHEMA_VERSION, "status": "daily_limit", "reason": str(error)}
        if dry_run:
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "dry-run",
                "rewritten": 0,
                "ready_runs": run_ids,
                "article_ids": article_ids,
                "base_sha": base_sha,
                "legacy_cutoff_count": LEGACY_ARTICLE_COUNT_CUTOFF,
                "legacy_rewrite_backlog": backlog_summary,
                "release_plan": namespace_plan.receipt(),
            }

        journal.selected_inputs = ready
        revalidate = _freeze_publish_revalidation(
            repo_root, queue_root, state_root, ready, base_sha, "rewrite", git, journal=journal, exact_run_ids=selected_run_ids
        )
        if policy is not None:
            prior_revalidate = revalidate
            def revalidate() -> None:
                prior_revalidate()
                assert_locale_quota(journal, queue_root, state_root, quota_slots,
                    **policy, publishing=True, existing_release=True)
        journal.prepare()
        journal.begin()
        release_id = _next_rewrite_release_id(repo_root)
        changed = [
            str(path.relative_to(repo_root))
            for path in journal.capture_article_apply(lambda: apply_rewrite_release(repo_root, release_id, candidates))
        ]
        version = journal.capture(
            lambda: _bump_patch_version(repo_root, namespace_plan)
        )
        evidence_dir = state_root / "evidence" / f"rewrite-{version}"
        if not journal.isolated:
            evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_rel = evidence_dir.relative_to(repo_root).as_posix() if evidence_dir.is_relative_to(repo_root) else str(evidence_dir)
        article_count = _public_article_count(repo_root)
        fixture_path = journal.capture(lambda: _sync_web_test_cache_token(repo_root, cache_token=release_id))
        changed.append(str(fixture_path.relative_to(repo_root)))
        journal.capture(
            lambda: _run_prerender(
                repo_root,
                required_article_modes={
                    article_id: "rewrite_existing_body"
                    for article_id in article_ids
                },
            )
        )
        journal.capture(lambda: _run_feed(repo_root))
        journal.capture(
            lambda: _prepend_rewrite_changelog(
                repo_root,
                version=version,
                article_count=article_count,
                run_ids=run_ids,
                article_ids=article_ids,
                evidence_path=evidence_rel,
            )
        )
        if run_tests:
            _run_release_tests(repo_root)
        commit_sha = _stage_commit_tag_push(
            repo_root,
            version,
            git,
            namespace_plan=namespace_plan,
            revalidate=revalidate,
            mutation_journal=journal,
            push=push,
            release_gate=release_gate,
            message=f"chore(content): publish Gemini rewrite release v{version}",
            extra_add_paths=["scripts/agy_content_publisher.py"],
            outcome_evidence_dir=evidence_dir,
            state_root=state_root,
            phase="rewrite",
            run_ids=run_ids,
            **({"publication_mode": "independent_locales"} if policy is not None else {}),
        )
        ledger = _load_ledger(state_root)
        entries, evidence = _publication_records(
            "rewrite", candidates, version=version, commit_sha=commit_sha,
            base_sha=base_sha, changed=changed, article_count=article_count,
            published_at=_now(), pushed=push,
            **({"independent_run_ids": run_ids} if policy is not None else {}),
        )
        ledger["rewrite_released_runs"].extend(entries)
        _write_json(_ledger_path(state_root), ledger)
        seeded_translation_runs = ([] if selected_run_ids is not None else
                                   _seed_pending_translations(repo_root, queue_root, state_root, publisher_journal=journal))
        evidence.update({
            "legacy_cutoff_count": LEGACY_ARTICLE_COUNT_CUTOFF,
            "legacy_rewrite_backlog": backlog_summary,
            "seeded_translation_runs": seeded_translation_runs,
        })
        evidence.update(_translation_seed_evidence(state_root))
        _write_json(evidence_dir / "rewrite-evidence.json", evidence)
        if push:
            _unresolved_push_path(state_root).unlink(missing_ok=True)
        return evidence


@formal_runtime.with_runtime_work_lease
@_recoverable_publish("translation", "translated")
def publish_ready_translation_runs(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    max_runs: int = DEFAULT_MAX_RUNS,
    dry_run: bool = False,
    push: bool = False,
    run_tests: bool = True,
    release_gate: bool = True,
    git: GitRunner = run_git,
    _transaction_base_sha: str | None = None,
    _mutation_journal: MutationJournal | None = None,
    exact_run_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """發布所有已通過的單語 run；退件留待最後修復且不阻塞通過者。"""
    policy = resolve_locale_policy(repo_root)
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    _exact_publish_lane(queue_root, state_root, selected_run_ids, max_runs, "translation")
    state_root.mkdir(parents=True, exist_ok=True)
    journal = _mutation_journal or MutationJournal(repo_root, git)
    with journal.state_scope(state_root) as admitted:
        if not admitted:
            return {"schema_version": SCHEMA_VERSION, "status": "busy", "translated": 0}
        base_sha = _transaction_base_sha or _assert_clean_origin_head(repo_root, git)
        ready = collect_ready_translation_runs(
            repo_root,
            queue_root,
            state_root,
            limit=max_runs,
            exact_run_ids=selected_run_ids,
        )
        if selected_run_ids is not None:
            _exact_article_identity(ready, "translation", selected_run_ids)
        if not ready:
            ledger = _load_ledger(state_root)
            status = "idle_rejects_only" if ledger["translation_deferred_runs"] else "idle"
            return {"schema_version": SCHEMA_VERSION, "status": status, "translated": 0, "base_sha": base_sha}
        ready_run_ids = [str(state["run_id"]) for state, _, _, _ in ready]
        namespace_plan = plan_release_namespace(repo_root, git)
        journal.select_runs(ready_run_ids)

        quota_slots = [] if policy is None else [(a.get("locale", "zh-TW"), a["source_article_id"])
                       for _, _, candidate, _ in ready for a in candidate["articles"]]
        if policy is not None:
            try:
                assert_locale_quota(journal, queue_root, state_root, quota_slots,
                    **policy, publishing=True, existing_release=True)
            except LocaleQuotaFull as error:
                return {"schema_version": SCHEMA_VERSION, "status": "daily_limit", "reason": str(error)}
        if dry_run:
            replacements = []
            for state, _brief, candidate, _review in ready:
                descriptor = (state.get("_approved_revision_stage") or {}).get("public_replacement")
                if descriptor is not None:
                    multilingual._locale_replacement_plan(repo_root, descriptor, candidate["articles"][0], str(state["run_id"]))
                    replacements.append({"run_id": state["run_id"], "state": "EXACT_OLD", "record_after_sha256": descriptor["replacement_record_sha256"], "module_after_sha256": descriptor["module_after_sha256"]})
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "dry-run",
                "translated": 0,
                "ready_runs": ready_run_ids,
                "base_sha": base_sha,
                "release_plan": namespace_plan.receipt(),
                "replacement_plans": replacements,
            }

        journal.selected_inputs = ready
        revalidate = _freeze_publish_revalidation(
            repo_root, queue_root, state_root, ready, base_sha, "translation", git, journal=journal, exact_run_ids=selected_run_ids
        )
        if policy is not None:
            prior_revalidate = revalidate
            def revalidate() -> None:
                prior_revalidate()
                assert_locale_quota(journal, queue_root, state_root, quota_slots,
                    **policy, publishing=True, existing_release=True)
        journal.prepare()
        journal.begin()
        changed: list[str] = []
        published: list[tuple[str, str, str, str | None, dict[str, Any] | None]] = []
        for state, _brief, candidate, _review in ready:
            run_id = str(state["run_id"])
            locale = str(candidate["articles"][0]["locale"])
            article_id = str(candidate["articles"][0]["source_article_id"])
            approved_stage = state.get("_approved_revision_stage")
            try:
                if isinstance(approved_stage, dict):
                    decisions = {
                        str(article["article_id"]): "APPROVE"
                        for article in candidate["articles"]
                    }
                    approval = pipeline.build_approval(
                        run_id,
                        candidate["articles"],
                        _review,
                        decisions,
                        PUBLISHER_ID,
                    )
                    def apply_staged_translation() -> list[Path]:
                        return multilingual.apply_approved_translations(
                            repo_root,
                            run_id,
                            _brief,
                            candidate,
                            _review,
                            approval,
                            public_replacement=approved_stage.get("public_replacement"),
                        )

                    paths = journal.capture_article_apply(apply_staged_translation)
                    staging_receipt_sha256 = str(approved_stage["receipt_sha256"])
                elif journal.isolated or selected_run_ids is not None:
                    multilingual.validate_translation_candidate(_brief, candidate)
                    pipeline.validate_review(_review, candidate["articles"])
                    if not _review_is_clean_approve(_review):
                        raise ValueError("translation run is not cleanly approved")
                    approval = pipeline.build_approval(
                        run_id, candidate["articles"], _review,
                        {str(article["article_id"]): "APPROVE" for article in candidate["articles"]}, PUBLISHER_ID,
                    )
                    journal.write_approval(Path(str(state["run_dir"])) / "approval.json", approval)
                    paths = journal.capture_article_apply(lambda: multilingual.apply_approved_translations(
                        repo_root, run_id, _brief, candidate, _review, approval,
                    ))
                    staging_receipt_sha256 = None
                else:
                    paths = journal.capture_article_apply(
                        lambda: multilingual.approve_and_apply_translation_run(
                            repo_root,
                            Path(str(state["run_dir"])),
                            PUBLISHER_ID,
                        )
                    )
                    staging_receipt_sha256 = None
            except ValueError as error:
                if selected_run_ids is not None and isinstance(error, PublishBlocked):
                    raise
                journal.deferred.append((run_id, f"translation apply failed: {error}"))
                continue
            changed.extend(str(path.relative_to(repo_root)) for path in paths)
            published.append((run_id, locale, article_id, staging_receipt_sha256, approved_stage))
        if not published:
            journal.flush_deferred()
            return {
                "schema_version": SCHEMA_VERSION,
                "status": "idle_rejects_only",
                "translated": 0,
                "base_sha": base_sha,
            }

        run_ids = [item[0] for item in published]
        locales = [item[1] for item in published]
        article_ids = [item[2] for item in published]
        version = journal.capture(
            lambda: _bump_patch_version(repo_root, namespace_plan)
        )
        evidence_dir = state_root / "evidence" / f"translation-{version}"
        if not journal.isolated:
            evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_rel = evidence_dir.relative_to(repo_root).as_posix() if evidence_dir.is_relative_to(repo_root) else str(evidence_dir)
        article_count = _public_article_count(repo_root)
        cache_token = f"agy-i18n-{version.replace('.', '-')}"
        changed.extend(
            str(path.relative_to(repo_root))
            for path in journal.capture(lambda: pipeline._bump_article_cache_queries(repo_root, cache_token))
        )
        fixture_path = journal.capture(lambda: _sync_web_test_cache_token(repo_root, cache_token=cache_token))
        changed.append(str(fixture_path.relative_to(repo_root)))
        journal.capture(lambda: _run_prerender(repo_root))
        journal.capture(lambda: _run_feed(repo_root))
        journal.capture(
            lambda: _prepend_translation_changelog(
                repo_root,
                version=version,
                article_count=article_count,
                run_ids=run_ids,
                locales=locales,
                evidence_path=evidence_rel,
            )
        )
        if run_tests:
            _run_release_tests(repo_root)
        commit_sha = _stage_commit_tag_push(
            repo_root,
            version,
            git,
            namespace_plan=namespace_plan,
            revalidate=revalidate,
            mutation_journal=journal,
            push=push,
            release_gate=release_gate,
            message=f"chore(content): publish multilingual release v{version}",
            outcome_evidence_dir=evidence_dir,
            state_root=state_root,
            phase="translation",
            run_ids=run_ids,
            prepared_context=(prepared_context := _translation_prepared_context(
                published, run_ids, base_sha, version, state_root, evidence_dir
            )),
        )
        canonical_finalization = None
        if prepared_context is not None and push:
            control = _read_json(_unresolved_push_path(state_root))
            canonical_finalization = _translation_finalization_records(repo_root, git, control, ready[0][2], ready[0][0]["_approved_revision_stage"]["public_replacement"])
        ledger = _load_ledger(state_root)
        for run_id, locale, article_id, staging_receipt_sha256, approved_stage in published:
            entry = canonical_finalization[0] if canonical_finalization is not None else {
                "run_id": run_id,
                "locale": locale,
                "article_id": article_id,
                "version": version,
                "commit_sha": commit_sha,
                "published_at": prepared_context["recorded_at"] if prepared_context is not None else _now(),
            }
            if staging_receipt_sha256 is not None:
                entry["staging_receipt_sha256"] = staging_receipt_sha256
            replacement = approved_stage.get("public_replacement") if isinstance(approved_stage, dict) else None
            if replacement is not None:
                entry.update({
                    "replaces_run_id": replacement["old_run_id"],
                    "replaced_record_sha256": replacement["old_record_sha256"],
                    "replacement_record_sha256": replacement["replacement_record_sha256"],
                    "replacement_module_before_sha256": replacement["module_before_sha256"],
                    "replacement_module_after_sha256": replacement["module_after_sha256"],
                    "publication_plan_digest": prepared_context["publication_plan_digest"],
                })
            ledger["translation_published_runs"].append(entry)
        _atomic_write_json(_ledger_path(state_root), ledger)
        evidence = canonical_finalization[1] if canonical_finalization is not None else {
            "schema_version": SCHEMA_VERSION,
            "status": "PUBLISHED_TRANSLATION",
            "base_sha": base_sha,
            "commit_sha": commit_sha,
            "version": version,
            "run_ids": run_ids,
            "locales": locales,
            "article_ids": article_ids,
            "changed": sorted(set(changed)),
            "public_article_count": article_count,
            "pushed": push,
        }
        _atomic_write_json(evidence_dir / "translation-evidence.json", evidence)
        if (evidence_dir / "translation-evidence.json").read_bytes() != json.dumps(evidence, ensure_ascii=False, indent=2).encode() + b"\n":
            raise PublishBlocked("translation evidence write differs")
        control_path = _unresolved_push_path(state_root)
        if prepared_context is not None and control_path.is_file():
            control = _read_json(control_path)
            if control.get("target_commit_sha") != commit_sha or control.get("run_id") != run_ids[0]:
                raise PublishBlocked("prepared translation control differs at finalization")
            _remove_prepared_control(state_root)
        return evidence


@formal_runtime.with_runtime_work_lease
def publish_ready_all(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    max_runs: int = DEFAULT_MAX_RUNS,
    dry_run: bool = False,
    push: bool = False,
    run_tests: bool = True,
    release_gate: bool = True,
    git: GitRunner = run_git,
    exact_run_ids: Iterable[str] | None = None,
    continuous_day: str | None = None,
) -> dict[str, Any]:
    """同一輪先處理新文、舊文，再發布已通過的多語版本。"""
    selected = _normalize_exact_run_ids(exact_run_ids)
    if selected is None and push and max_runs > 1 and not dry_run:
        raise PublishBlocked("multi-run aggregate push requires bounded batch NEW entry")
    lane = _exact_publish_lane(queue_root, state_root, selected, max_runs)
    if lane is not None:
        publishers = {"create": publish_ready_runs, "rewrite": publish_ready_rewrite_runs,
                      "translation": publish_ready_translation_runs}
        result = publishers[lane](
            repo_root, queue_root, state_root, max_runs=max_runs, dry_run=dry_run,
            push=push, run_tests=run_tests, release_gate=release_gate, git=git,
            exact_run_ids=selected,
            **({"continuous_day": continuous_day} if continuous_day is not None else {}),
        )
        results = {name: {"status": "idle", "selected": False} for name in publishers}
        results[lane] = result
        return {"schema_version": SCHEMA_VERSION,
                "status": "ok" if result.get("status") in SUCCESS_STATUSES else "failed", **results}
    selector_kwargs = {}
    create_result = publish_ready_runs(
        repo_root,
        queue_root,
        state_root,
        max_runs=max_runs,
        dry_run=dry_run,
        push=push,
        run_tests=run_tests,
        release_gate=release_gate,
        git=git,
        **selector_kwargs,
    )
    # 前一條 lane 已因等鎖耗盡回 busy 時，其餘 lane 不再進入 state_scope 空等：
    # 三條 lane 各等滿單次上限會吃掉整行程預算（20s*3），超過守門員
    # RECOVERY_SHUTDOWN_TIMEOUT_SECONDS=30 的回滾逾時。
    def _busy_short_circuit(lane: str) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "status": "busy",
                "reason": "state_lock_busy_upstream_lane", "lane": lane}

    if create_result.get("status") == "busy":
        rewrite_result = _busy_short_circuit("rewrite")
        translation_result = _busy_short_circuit("translation")
    else:
        rewrite_result = publish_ready_rewrite_runs(
            repo_root,
            queue_root,
            state_root,
            max_runs=max_runs,
            dry_run=dry_run,
            push=push,
            run_tests=run_tests,
            release_gate=release_gate,
            git=git,
            **selector_kwargs,
        )
        if rewrite_result.get("status") == "busy":
            translation_result = _busy_short_circuit("translation")
        else:
            translation_result = publish_ready_translation_runs(
                repo_root,
                queue_root,
                state_root,
                max_runs=max_runs,
                dry_run=dry_run,
                push=push,
                run_tests=run_tests,
                release_gate=release_gate,
                git=git,
                **selector_kwargs,
            )
    create_ok = create_result.get("status") in SUCCESS_STATUSES
    rewrite_ok = rewrite_result.get("status") in SUCCESS_STATUSES
    translation_ok = translation_result.get("status") in SUCCESS_STATUSES
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "ok" if create_ok and rewrite_ok and translation_ok else "failed",
        "create": create_result,
        "rewrite": rewrite_result,
        "translation": translation_result,
    }


def _continuous_blocker(
    state_root: Path, reason: str, day: str,
    sender: capacity_guard.OperatorAlertSender | None,
) -> dict[str, Any]:
    state_file = state_root / "continuous-publisher-stop.json"
    incident_id = f"continuous-publisher-{day}-{reason}"
    with capacity_guard._state_writer_lock(state_file):
        previous, error = capacity_guard._read_state(state_file)
        if error:
            raise PublishBlocked("continuous publisher stop state is unreadable")
        if previous.get("status") == "OPERATOR_REQUIRED":
            incident = previous.get("recovery_incident") or {}
            if incident.get("incident_id") != incident_id:
                return {"schema_version": SCHEMA_VERSION, "status": "OPERATOR_REQUIRED",
                        "reason": incident.get("authorization_blocker", "previous_stop")}
        else:
            timestamp = time.time()
            previous = {
                "schema_version": 2, "status": "OPERATOR_REQUIRED", "reasons": [reason],
                "recovery_incident": {
                    "incident_id": incident_id, "schema_version": 2,
                    "status": "OPERATOR_REQUIRED", "started_epoch": timestamp,
                    "trigger_reasons": [reason], "authorization_blocker": reason,
                },
            }
            capacity_guard._write_state(state_file, previous)
    result = {"schema_version": SCHEMA_VERSION, "status": "OPERATOR_REQUIRED",
              "reason": reason, "state_file": str(state_file)}
    if sender is not None:
        result["operator_alert"] = capacity_guard.deliver_operator_required_alert(
            state_file, sender
        )
    return result


def _quota_ready_new_runs(
    repo_root: Path, queue_root: Path, state_root: Path, usage: dict[str, Any],
    *, record_attempt: bool = True,
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """在原collector的limit之前限域語系；成功及失敗都由原facts讓位。"""
    locales = usage["enabled_locales"]
    ordered = sorted(locales, key=lambda locale: (
        usage["last_activity"][locale], usage["published"][locale] + usage["retry_attempts"][locale],
        locales.index(locale)))
    states = [_read_json(path) for path in _run_files(queue_root)]
    for locale in ordered:
        remaining = min(usage["per_locale_limit"] - usage["published"][locale],
                        usage["daily_total"] - usage["global_published"])
        if remaining <= 0 or usage["legacy_in_flight"][locale]:
            continue
        exact = []
        for state in states:
            binding = state.get("create_input")
            state_locale = (binding.get("source") or {}).get("locale") if isinstance(binding, dict) else "zh-TW"
            identity = state.get("identity_envelope") or {}
            if (state.get("status") == "complete" and state_locale == locale
                    and identity.get("mode") == "create" and identity.get("article_ids")
                    and state["run_id"] in usage["dispatch_run_ids"]
                    and _retry_eligible(state_root, "create", state["run_id"])):
                exact.append(state["run_id"])
        if not exact:
            continue
        try:
            ready = collect_ready_runs(queue_root, state_root, limit=len(exact), repo_root=repo_root, exact_run_ids=exact)
        except OSError as error:
            import errno
            # 只讓位已驗身分run內可證的暫時artifact讀錯；共享／無範圍錯誤仍原樣阻擋。
            if (error.errno not in {errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.ETIMEDOUT}
                    or not isinstance(error.filename, str) or error.filename2 is not None):
                raise
            failed_file = Path(error.filename)
            affected = [state["run_id"] for state in states if state["run_id"] in exact
                        and failed_file in {Path(state["run_dir"]) / "candidate.json", Path(state["run_dir"]) / "review.json"}
                        and failed_file.resolve() == failed_file]
            if len(affected) != 1:
                raise
            if record_attempt:
                _record_retry_failure(state_root, "create", affected, error, failed_file)
            continue
        for item in ready:
            articles = item[1]["articles"]
            if (len(articles) <= remaining
                    and all(article.get("locale", "zh-TW") == locale for article in articles)):
                return [item]
    return []


def _quota_ready_existing_runs(
    repo_root: Path, queue_root: Path, state_root: Path, usage: dict[str, Any], lane: str,
) -> list:
    """只排空已登記的舊lane，先依啟用語系限域再套原collector。"""
    from scripts import agy_gemini_coordinator as coordinator
    selected = set(usage["dispatch_run_ids"])
    exact = []
    for file in _run_files(queue_root):
        state = _read_json(file)
        identity = state.get("identity_envelope") or {}
        if state["run_id"] not in selected or state.get("status") != "complete" or identity.get("lane") != lane:
            continue
        brief = _read_json(Path(state["run_dir"]) / "brief.json")
        locales = ({a["locale"] for a in brief["articles"]} if identity["mode"] == "translate_existing" else {"zh-TW"})
        if locales <= set(usage["enabled_locales"]):
            exact.append(state["run_id"])
    if not exact:
        return []
    if lane == "rewrite":
        records = legacy_article_records(repo_root)
        ready = collect_ready_rewrite_runs(queue_root, state_root, limit=len(exact), repo_root=repo_root,
            allowed_article_ids={str(a["id"]) for a in records}, exact_run_ids=exact)
        ready = _filter_rewrite_runs_with_current_sources(repo_root, state_root, ready, quarantine=True)
    else:
        ready = collect_ready_translation_runs(repo_root, queue_root, state_root, limit=len(exact), lane=lane, exact_run_ids=exact)
    for item in ready:
        candidate = item[1] if lane == "rewrite" else item[2]
        counts: dict[str, int] = {}
        for article in candidate["articles"]:
            locale = article.get("locale", "zh-TW")
            counts[locale] = counts.get(locale, 0) + 1
        if (usage["global_published"] + sum(counts.values()) <= usage["daily_total"]
                and all(usage["published"][l] + n <= usage["per_locale_limit"] for l,n in counts.items())):
            return [item]
    return []


def _select_continuous_run(
    repo_root: Path, queue_root: Path, state_root: Path,
    start: int, git: GitRunner, *, record_attempt: bool = True,
    daily_total: int | None = None, enabled_locales: Iterable[str] | None = None,
) -> tuple[str, str, str] | None | str:
    """鎖內先記線別嘗試，讓例外與交易失敗也能在下個 tick 讓位。"""
    configured_policy = resolve_locale_policy(repo_root)
    policy = resolve_locale_policy(repo_root, daily_total=daily_total, enabled_locales=enabled_locales)
    if policy is not None:
        daily_total, enabled_locales = policy["daily_total"], policy["enabled_locales"]
    if daily_total is not None or enabled_locales is not None:
        if daily_total is None or enabled_locales is None:
            raise PublishBlocked("locale quota requires explicit total and enabled locales")
        enabled_locales = tuple(enabled_locales)
    journal = MutationJournal(repo_root, git)
    with journal.state_scope(state_root) as admitted:
        if not admitted:
            return "busy"
        # 選取只改queue／ledger／cursor，repo registry仍為固定view。
        inventory_by_locale: dict[str, list[dict[str, Any]]] = {}
        possible_lanes: set[str] | None = None
        cursor_file = state_root / "continuous-publisher-attempt.json"
        if cursor_file.is_symlink():
            raise PublishBlocked("continuous publisher attempt state is untrusted")
        if cursor_file.exists():
            try:
                cursor = _read_json(cursor_file)
                if (not isinstance(cursor, dict)
                        or set(cursor) != {"last_attempted_lane", "attempted_at"}
                        or cursor["last_attempted_lane"] not in CONTINUOUS_LANES
                        or datetime.fromisoformat(cursor["attempted_at"]).tzinfo is None):
                    raise ValueError("invalid attempt state")
            except (OSError, ValueError, TypeError) as error:
                raise PublishBlocked("continuous publisher attempt state is invalid") from error
            start = (CONTINUOUS_LANES.index(cursor["last_attempted_lane"]) + 1) % len(CONTINUOUS_LANES)
        if record_attempt and daily_total is None:
            # 單篇 exact 發布略過翻譯交接，由正常週期沿同一鎖補交既有來源。
            _seed_pending_translations(repo_root, queue_root, state_root, atomic_ledger=True, publisher_journal=journal)
        if configured_policy is not None and record_attempt:
            _seed_pending_translations(repo_root, queue_root, state_root, atomic_ledger=True, publisher_journal=journal)
        if configured_policy is not None:
            ledger = _load_ledger(state_root)
            finished = {entry.get("run_id") for bucket in (
                "published_runs", "rewrite_released_runs", "translation_published_runs",
            ) for entry in ledger[bucket] if isinstance(entry, dict)}
            quarantined = {entry.get("run_id") for entry in ledger["quarantined_runs"]
                           if isinstance(entry, dict)}
            states = [_read_json(path) for path in _run_files(queue_root)]
            possible_lanes = set()
            for state in states:
                if not isinstance(state, dict) or (
                    state.get("status") == "complete" and state.get("run_id") not in finished
                    and not (state.get("mode") == "create" and state.get("run_id") in quarantined)
                ):
                    lane = state.get("lane") if isinstance(state, dict) else None
                    if lane not in CONTINUOUS_LANES:
                        possible_lanes = set(CONTINUOUS_LANES)  # 身分不明仍走原完整驗證。
                        break
                    possible_lanes.add(lane)
            if not possible_lanes:
                # 僅排除本輪不可能發布的情況；idle 出口仍在鎖外完整驗 quota／歷史。
                return None
        for offset in range(len(CONTINUOUS_LANES)):
            lane = CONTINUOUS_LANES[(start + offset) % len(CONTINUOUS_LANES)]
            if possible_lanes is not None and lane not in possible_lanes:
                continue
            if daily_total is not None and configured_policy is None and lane != "new":
                # 明示隔離語系配置只選native新文；既有翻譯工作留原件，不結案或清queue。
                continue
            if record_attempt:
                # 線別查詢也可能拋錯；先落盤，不宣稱已套用或取得重試授權。
                _atomic_write_json(cursor_file, {
                    "last_attempted_lane": lane,
                    "attempted_at": datetime.now(CONTINUOUS_TIMEZONE).isoformat(),
                })
            if lane == "new":
                if daily_total is None:
                    ready = collect_ready_runs(queue_root, state_root, limit=1, repo_root=repo_root)
                else:
                    usage = locale_daily_quota_usage(repo_root, queue_root, state_root,
                        datetime.now(CONTINUOUS_TIMEZONE).date().isoformat(),
                        daily_total=daily_total, enabled_locales=enabled_locales,
                        publisher_journal=journal, _inventory_by_locale=inventory_by_locale)
                    ready = _quota_ready_new_runs(repo_root, queue_root, state_root, usage, record_attempt=record_attempt)
                phase = "create"
            elif configured_policy is not None:
                usage = locale_daily_quota_usage(repo_root, queue_root, state_root,
                    datetime.now(CONTINUOUS_TIMEZONE).date().isoformat(), **configured_policy,
                    publisher_journal=journal, _inventory_by_locale=inventory_by_locale)
                ready = _quota_ready_existing_runs(repo_root, queue_root, state_root, usage, lane)
                phase = "rewrite" if lane == "rewrite" else "translation"
            elif lane == "rewrite":
                legacy_records = legacy_article_records(repo_root)
                ready = collect_ready_rewrite_runs(
                    queue_root, state_root, limit=1, repo_root=repo_root,
                    allowed_article_ids={str(item["id"]) for item in legacy_records},
                )
                ready = _filter_rewrite_runs_with_current_sources(
                    repo_root, state_root, ready, quarantine=True,
                )
                phase = "rewrite"
            else:
                ready = collect_ready_translation_runs(
                    repo_root, queue_root, state_root, limit=1, lane=lane,
                )
                phase = "translation"
            if ready:
                run_id = str(ready[0][0]["run_id"])
                _exact_article_identity(ready, phase, frozenset({run_id}))
                return lane, phase, run_id
    return None


def _pages_snapshot(repo_root: Path, entry: dict, git: GitRunner) -> dict:
    """綁目前遠端 main 與主入口既有交易 checkout 的最新已推送正文。"""
    remote = git(repo_root, ["ls-remote", "origin", "refs/heads/main"], None).split()
    if (len(remote) != 2 or re.fullmatch(r"[0-9a-f]{40}", remote[0]) is None
            or remote[0] != git(repo_root, ["rev-parse", "HEAD"], None)):
        raise PublishBlocked("pages remote snapshot changed")
    git(repo_root, ["merge-base", "--is-ancestor", entry["commit_sha"], remote[0]], None)
    if entry.get("locale"):
        records = [r for r in multilingual._locale_inventory(repo_root)
                   if r.get("articleId") == entry["article_id"] and r.get("locale") == entry["locale"]]
        if len(records) != 1 or entry["locale"] not in NATIVE_LOCALES:
            raise PublishBlocked("pages translated article identity differs")
        record = records[0]
        path = f'/{entry["locale"]}{record["sourcePath"]}'
        sections = record["bodySections"]
    else:
        article_ids = entry["article_ids"]
        if len(article_ids) != 1:
            raise PublishBlocked("pages latest publication is not one article")
        record = pipeline._existing_rewrite_inventory(repo_root)[article_ids[0]]
        path, sections = record["canonicalPath"], record["currentBody"]
    paragraphs = [paragraph for section in sections for paragraph in section["paragraphs"]]
    return {"observed_remote_commit": remote[0], "url": pages_deploy.PUBLIC_ORIGIN + path,
            "body_sha256": pages_deploy.body_digest(paragraphs), "paragraph_count": len(paragraphs)}


def _pages_deploy_tick(repo_root: Path, state_root: Path, git: GitRunner, *,
                       post: Callable[[], dict] | None = None,
                       verify: Callable[[dict], dict] | None = None) -> dict:
    journal = MutationJournal(repo_root, git)
    with journal.state_scope(state_root) as admitted:
        if not admitted:
            return {"status": "busy"}
        ledger = _load_ledger(state_root)
        entries = [entry for key in ("published_runs", "rewrite_released_runs", "translation_published_runs")
                   for entry in ledger[key]]
        latest = max(entries, key=lambda entry: (
            datetime.fromisoformat(entry["published_at"]),
            tuple(int(part) for part in entry["version"].split(".")),
        )) if entries else None
        identity = (f'{latest["commit_sha"]}:{latest["run_id"]}:{latest.get("locale", "zh-Hant")}'
                    if latest else None)
        return pages_deploy.tick(
            state_root / "pages-deployment.json", identity,
            lambda: _pages_snapshot(repo_root, latest, git), _atomic_write_json,
            post=post or pages_deploy.post_from_keychain,
            verify=verify or pages_deploy.verify_public_body,
        )


def _continuous_preexisting_stop(
    state_root: Path,
    alert_sender: capacity_guard.OperatorAlertSender | None,
) -> dict[str, Any] | None:
    """讓 CLI 與 tick 共用停送判斷；既有停送先於交易建立。"""
    stop_file = state_root / "continuous-publisher-stop.json"
    previous_stop, stop_error = capacity_guard._read_state(stop_file)
    if stop_error:
        raise PublishBlocked("continuous publisher stop state is unreadable")
    if stop_file.exists() and not capacity_guard._state_file_is_private(stop_file):
        raise PublishBlocked("continuous publisher stop state identity is untrusted")
    if previous_stop.get("status") == "OPERATOR_REQUIRED":
        result = {"schema_version": SCHEMA_VERSION, "status": "OPERATOR_REQUIRED",
                  "reason": "previous_stop", "state_file": str(stop_file)}
        if alert_sender is not None:
            result["operator_alert"] = capacity_guard.deliver_operator_required_alert(
                stop_file, alert_sender
            )
        return result
    return None


def _batch_new_guard(queue_root: Path, state_root: Path, day: str, articles: int) -> None:
    """批次在持有 publisher writer 鎖時重驗既有停送與每日文章額度。"""
    if day != datetime.now(CONTINUOUS_TIMEZONE).date().isoformat():
        raise PublishBlocked("batch NEW day rolled over")
    if _continuous_preexisting_stop(state_root, None) is not None:
        raise PublishBlocked("batch NEW is stopped")
    used, _ = _continuous_daily_usage(queue_root, state_root, day)
    if used + articles > CONTINUOUS_DAILY_MAX_ARTICLES:
        raise PublishBlocked("batch NEW exceeds daily article limit")


def _continuous_preferred_new_batch(
    repo_root: Path, queue_root: Path, state_root: Path, *, day: str, before: int,
    git: GitRunner, alert_sender: capacity_guard.OperatorAlertSender | None,
) -> dict[str, Any] | None:
    """只在原線別輪到 NEW 時嘗試合批；開始交易後不再降級重發。"""
    if before + 2 > CONTINUOUS_DAILY_MAX_ARTICLES:
        return None
    with MutationJournal(repo_root, git).state_scope(state_root) as admitted:
        if not admitted:
            return {"schema_version": SCHEMA_VERSION, "status": "busy"}
        ready = collect_ready_runs(queue_root, state_root, limit=2, repo_root=repo_root)
        if len(ready) != 2 or any(len(candidate["articles"]) != 1 for _, candidate, _ in ready):
            return None
    # 原生批次自行重新取得交易鎖並重驗候選、stop、quota及remote；peek不保留候選。
    result = publish_ready_runs(
        repo_root, queue_root, state_root, max_runs=2, push=True,
        run_tests=True, release_gate=True, git=git, batch_day=day,
    )
    if result.get("status") != "PUBLISHED":
        return {"schema_version": SCHEMA_VERSION, "status": result.get("status"),
                "lane": "new", "result": result}
    run_ids, article_ids = result.get("run_ids"), result.get("article_ids")
    if (not isinstance(run_ids, list) or len(run_ids) != 2
            or any(not isinstance(rid, str) or not rid for rid in run_ids)
            or len(set(run_ids)) != 2 or not isinstance(article_ids, list)
            or len(article_ids) != 2 or any(not isinstance(aid, str) or not aid for aid in article_ids)
            or len(set(article_ids)) != 2):
        return _continuous_blocker(state_root, "publication_readback_mismatch", day, alert_sender)
    end_day = datetime.now(CONTINUOUS_TIMEZONE).date().isoformat()
    try:
        after, observed_lane = _continuous_daily_usage(queue_root, state_root, end_day)
    except (PublishBlocked, OSError, ValueError):
        return _continuous_blocker(state_root, "publication_readback_mismatch", day, alert_sender)
    matching = [entry for entry in _load_ledger(state_root)["published_runs"]
                if entry.get("run_id") in run_ids]
    # 原生 article_ids 另有排序；依實際完成的run讀回既有queue來源，不zip或保留peek。
    source_articles: dict[str, list[str]] = {}
    try:
        for path in _run_files(queue_root):
            try:
                state = _read_json(path)
            except (OSError, ValueError):
                continue
            if not isinstance(state, dict) or state.get("run_id") not in run_ids:
                continue
            rid = state["run_id"]
            if rid in source_articles or state.get("lane") != "new":
                raise ValueError("batch owner source is duplicated or differs")
            state_result = state.get("result") if isinstance(state.get("result"), dict) else {}
            run_dir = Path(str(state.get("run_dir") or ""))
            candidate_path = Path(str(state_result.get("candidate") or run_dir / "candidate.json"))
            if (not run_dir.is_absolute() or run_dir.resolve() != run_dir
                    or candidate_path != run_dir / "candidate.json"
                    or candidate_path.resolve() != candidate_path):
                raise ValueError("batch owner source differs from registered run")
            candidate = _read_json(candidate_path)
            if (not isinstance(candidate, dict) or candidate.get("run_id") != rid
                    or not isinstance(candidate.get("articles"), list) or len(candidate["articles"]) != 1):
                raise ValueError("batch owner article identity differs")
            source_articles[rid] = [candidate["articles"][0]["id"]]
    except (OSError, ValueError, KeyError, TypeError):
        return _continuous_blocker(state_root, "publication_readback_mismatch", day, alert_sender)
    owners_valid = (
        len(matching) == 2 and {entry.get("run_id") for entry in matching} == set(run_ids)
        and set(source_articles) == set(run_ids)
        and all(entry.get("commit_sha") == result.get("commit_sha")
                and entry.get("version") == result.get("version")
                and entry.get("article_ids") == source_articles[entry["run_id"]]
                and datetime.fromisoformat(entry["published_at"]).astimezone(CONTINUOUS_TIMEZONE).date().isoformat() == day
                for entry in matching)
        and {aid for entry in matching for aid in entry["article_ids"]} == set(article_ids)
    )
    if (end_day != day or after != before + 2 or observed_lane != "new"
            or result.get("pushed") is not True or not result.get("commit_sha")
            or not result.get("version") or not owners_valid):
        return _continuous_blocker(state_root, "publication_readback_mismatch", day, alert_sender)
    return {"schema_version": SCHEMA_VERSION, "status": "PUBLISHED", "lane": "new",
            "run_id": run_ids[0], "run_ids": run_ids, "daily_articles": after,
            "result": result, "deployment": {"status": "not_enabled"}}


@formal_runtime.with_runtime_work_lease
def publish_continuous_tick(
    repo_root: Path,
    queue_root: Path,
    state_root: Path,
    *,
    max_runs: int = 1,
    dry_run: bool = False,
    push: bool = False,
    run_tests: bool = True,
    release_gate: bool = True,
    git: GitRunner = run_git,
    alert_sender: capacity_guard.OperatorAlertSender | None = None,
    pages_enabled: bool = False,
    pages_post: Callable[[], dict] | None = None,
    pages_verify: Callable[[dict], dict] | None = None,
    prefer_new_batch_size: int | None = None,
) -> dict[str, Any]:
    """四線輪流，每次只交一個既有 G1 exact 交易。"""
    policy = resolve_locale_policy(repo_root)
    if policy is not None and prefer_new_batch_size is not None:
        raise PublishBlocked("independent locale tick uses original single-run publication, not legacy mixed batch")
    if max_runs != 1 or (not dry_run and not push):
        raise PublishBlocked("continuous tick requires max_runs=1 and push")
    if prefer_new_batch_size is not None and (
        type(prefer_new_batch_size) is not int or prefer_new_batch_size != 2
        or not push or dry_run or not run_tests or not release_gate or pages_enabled
    ):
        raise PublishBlocked("preferred NEW batch requires size 2, push and full gates without pages or dry-run")
    stopped = _continuous_preexisting_stop(state_root, alert_sender)
    if stopped is not None:
        return stopped
    _assert_no_unresolved_push(state_root)
    deployment = {"status": "not_enabled"}
    if pages_enabled and not dry_run:
        deployment = _pages_deploy_tick(
            repo_root, state_root, git, post=pages_post, verify=pages_verify,
        )
        if deployment["status"] == "busy":
            return {"schema_version": SCHEMA_VERSION, "status": "busy"}
        if deployment["status"] == "OPERATOR_REQUIRED":
            return _continuous_blocker(
                state_root, deployment["reason"],
                datetime.now(CONTINUOUS_TIMEZONE).date().isoformat(), alert_sender,
            )
    day = datetime.now(CONTINUOUS_TIMEZONE).date().isoformat()
    before, last_lane = _continuous_daily_usage(queue_root, state_root, day)
    limit = policy["daily_total"] if policy is not None else CONTINUOUS_DAILY_MAX_ARTICLES
    if policy is not None and (not policy["enabled_locales"] or before >= limit):
        return {"schema_version": SCHEMA_VERSION, "status": "daily_limit", "daily_articles": before}
    if before >= CONTINUOUS_DAILY_MAX_ARTICLES and policy is None:
        return _continuous_blocker(
            state_root, "daily_publish_limit_reached", day, alert_sender
        )
    start = (
        (CONTINUOUS_LANES.index(last_lane) + 1) % len(CONTINUOUS_LANES)
        if last_lane is not None else 0
    )
    selected = _select_continuous_run(
        repo_root, queue_root, state_root, start, git, record_attempt=not dry_run,
        **(policy or {}),
    )
    if selected == "busy":
        return {"schema_version": SCHEMA_VERSION, "status": "busy"}
    if selected is not None:
        lane, phase, run_id = selected
        if prefer_new_batch_size is not None and lane == "new":
            batch = _continuous_preferred_new_batch(
                repo_root, queue_root, state_root, day=day, before=before,
                git=git, alert_sender=alert_sender,
            )
            if batch is not None:
                return batch
        aggregate = publish_ready_all(
            repo_root, queue_root, state_root, max_runs=1, dry_run=dry_run,
            push=push, run_tests=run_tests, release_gate=release_gate, git=git,
            exact_run_ids=[run_id], continuous_day=day if not dry_run else None,
        )
        lane_result = aggregate[phase]
        status = lane_result.get("status")
        if status == "daily_limit" and policy is not None:
            return {"schema_version": SCHEMA_VERSION, "status": "daily_limit", "lane": lane, "run_id": run_id}
        if status == "daily_limit":
            return _continuous_blocker(
                state_root, "daily_publish_limit_reached", day, alert_sender
            )
        if status not in {"PUBLISHED", "PUBLISHED_REWRITE", "PUBLISHED_TRANSLATION"}:
            return {"schema_version": SCHEMA_VERSION, "status": status,
                    "lane": lane, "run_id": run_id, "result": lane_result}
        if dry_run:
            return {"schema_version": SCHEMA_VERSION, "status": "dry-run",
                    "lane": lane, "run_id": run_id, "result": lane_result}
        end_day = datetime.now(CONTINUOUS_TIMEZONE).date().isoformat()
        after, observed_lane = _continuous_daily_usage(queue_root, state_root, end_day)
        bucket = {
            "create": "published_runs", "rewrite": "rewrite_released_runs",
            "translation": "translation_published_runs",
        }[phase]
        matching = [entry for entry in _load_ledger(state_root)[bucket]
                    if entry.get("run_id") == run_id
                    and entry.get("commit_sha") == lane_result.get("commit_sha")]
        recorded_day = (
            datetime.fromisoformat(matching[0]["published_at"])
            .astimezone(CONTINUOUS_TIMEZONE).date().isoformat()
            if len(matching) == 1 else None
        )
        count_valid = after == before + 1 if end_day == day else 1 <= after <= limit
        if (not count_valid or recorded_day != end_day
                or observed_lane != lane or len(matching) != 1
                or lane_result.get("pushed") is not (push if policy is not None else True)
                or lane_result.get("run_ids") != [run_id]):
            return _continuous_blocker(
                state_root, "publication_readback_mismatch", day, alert_sender
            )
        return {"schema_version": SCHEMA_VERSION, "status": status,
                "lane": lane, "run_id": run_id, "daily_articles": after,
                "result": lane_result, "deployment": deployment}
    if policy is not None:
        usage = locale_daily_quota_usage(repo_root, queue_root, state_root, day, **policy)
        return {"schema_version": SCHEMA_VERSION, "status": "idle", "daily_articles": before,
                "per_locale_limit": usage["per_locale_limit"], "published_by_locale": usage["published"],
                "legacy_in_flight": usage["legacy_in_flight"], "deployment": deployment}
    return {"schema_version": SCHEMA_VERSION, "status": "idle",
            "daily_articles": before, "deployment": deployment}


def parse_args() -> argparse.Namespace:
    class OnceNewBatchSize(argparse.Action):
        """拒絕重複的 opt-in；不能以後值覆蓋已宣告的旗標。"""
        def __call__(self, parser, namespace, values, option_string=None):
            if getattr(namespace, self.dest, None) is not None:
                parser.error("--prefer-new-batch-size must occur once")
            setattr(namespace, self.dest, int(values))

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--locale-policy", type=Path)
    parser.add_argument("--queue-root", type=Path)
    parser.add_argument("--state-root", type=Path, default=Path(".work/content-publisher"))
    parser.add_argument("--max-runs", type=int, default=DEFAULT_MAX_RUNS)
    parser.add_argument("--exact-run-id", action="append")
    parser.add_argument("--all-stop-receipt", type=Path)
    parser.add_argument("--all-stop-sha256")
    parser.add_argument("--exact-fresh-ja-run-id")
    parser.add_argument("--prepare-exact-fresh-ja-source-run-id")
    parser.add_argument("--prepare-exact-fresh-ja-article-id")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--rewrite-release", action="store_true")
    parser.add_argument("--include-rewrites", action="store_true")
    parser.add_argument("--continuous-tick", action="store_true")
    parser.add_argument("--prefer-new-batch-size", choices=("2",), action=OnceNewBatchSize)
    parser.add_argument("--pages-deploy", action="store_true")
    parser.add_argument("--new-only", action="store_true")
    parser.add_argument("--batch-new", action="store_true")
    parser.add_argument("--legacy-report", action="store_true")
    parser.add_argument("--reconcile-unresolved-push", action="store_true",
                        help="獨立維護模式：核對已發布結果並補齊帳證；不得搭配發布模式")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--deployment-preflight", action="store_true")
    parser.add_argument(
        "--manifest-authorized-deployment-preflight",
        action="store_true",
    )
    parser.add_argument("--runtime-manifest-authority", type=Path)
    parser.add_argument("--expected-manifest-digest")
    parser.add_argument(
        "--recover-exhausted-create-run",
        action="append",
        default=[],
    )
    parser.add_argument(
        "--recover-exhausted-rewrite-run",
        action="append",
        default=[],
    )
    parser.add_argument("--recover-review-quarantine-run")
    parser.add_argument("--expected-retry-error")
    parser.add_argument("--expected-quarantine-reason")
    parser.add_argument("--expected-recovery-digest")
    parser.add_argument("--recovery-reason")
    parser.add_argument("--expected-repo-root", type=Path)
    parser.add_argument("--expected-queue-root", type=Path)
    parser.add_argument("--expected-state-root", type=Path)
    parser.add_argument("--expected-runtime-sha")
    parser.add_argument("--expected-runtime-digest")
    parser.add_argument(
        "--expected-push-mode",
        choices=("push", "no-push"),
    )
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--skip-release-gate", action="store_true")
    return parser.parse_args()


def _run_publisher_cli(args: argparse.Namespace | None = None) -> int:
    if args is None:
        args = parse_args()
    stopped = _STOPPED_EXACT.get()
    if getattr(args, "all_stop_receipt", None) is not None and stopped is None:
        raise PublishBlocked("停止交接缺少已驗工作租約")

    batch_new = bool(getattr(args, "batch_new", False))
    reconcile_push = bool(getattr(args, "reconcile_unresolved_push", False))
    if reconcile_push and (
        any(getattr(args, name, False) for name in (
            "push", "dry_run", "rewrite_release", "include_rewrites", "new_only",
            "legacy_report", "deployment_preflight", "manifest_authorized_deployment_preflight",
            "skip_tests", "skip_release_gate", "recover_exhausted_create_run",
            "recover_exhausted_rewrite_run", "recover_review_quarantine_run",
        ))
        or any(getattr(args, name, None) is not None for name in (
            "exact_run_id", "exact_fresh_ja_run_id", "prepare_exact_fresh_ja_source_run_id",
            "prepare_exact_fresh_ja_article_id", "runtime_manifest_authority",
            "expected_manifest_digest", "expected_retry_error", "expected_quarantine_reason",
            "expected_recovery_digest", "recovery_reason",
        ))
    ):
        raise SystemExit("--reconcile-unresolved-push cannot be combined with other operation modes or selectors")
    new_only = bool(getattr(args, "new_only", False))
    exact_run_ids = _normalize_exact_run_ids(
        getattr(args, "exact_run_id", None)
    )
    fresh_ja_run_id = getattr(args, "exact_fresh_ja_run_id", None)
    fresh_ja_prepare_values = (
        getattr(args, "prepare_exact_fresh_ja_source_run_id", None),
        getattr(args, "prepare_exact_fresh_ja_article_id", None),
    )
    fresh_ja_prepare = any(value is not None for value in fresh_ja_prepare_values)
    if fresh_ja_prepare and not all(value is not None for value in fresh_ja_prepare_values):
        raise SystemExit("exact fresh JA prepare requires source run and article ids")
    if fresh_ja_prepare and fresh_ja_run_id is not None:
        raise SystemExit("exact fresh JA prepare returns the deterministic run id; publish it in a later command")
    if fresh_ja_run_id is not None and exact_run_ids is not None:
        raise SystemExit("--exact-fresh-ja-run-id cannot be combined with --exact-run-id")
    continuous_tick = bool(getattr(args, "continuous_tick", False))
    prefer_new_batch_size = getattr(args, "prefer_new_batch_size", None)
    if prefer_new_batch_size is not None and (
        type(prefer_new_batch_size) is not int or prefer_new_batch_size != 2
        or not continuous_tick or batch_new or not args.push or args.dry_run
        or args.skip_tests or args.skip_release_gate or getattr(args, "pages_deploy", False)
        or any(getattr(args, name, False) for name in (
            "deployment_preflight", "manifest_authorized_deployment_preflight",
            "recover_exhausted_create_run", "recover_exhausted_rewrite_run", "recover_review_quarantine_run",
        ))
    ):
        raise SystemExit("preferred NEW batch requires full continuous tick gates and size 2")
    if getattr(args, "pages_deploy", False) and not continuous_tick:
        raise SystemExit("pages deployment requires continuous tick")
    if continuous_tick and (
        not args.include_rewrites or args.max_runs != 1
        or exact_run_ids is not None or fresh_ja_run_id is not None
        or fresh_ja_prepare or args.rewrite_release or args.new_only
        or args.legacy_report or args.reconcile_unresolved_push
    ):
        raise SystemExit("continuous tick requires include-rewrites, max-runs 1, and no other selector")
    if continuous_tick and not args.dry_run and not args.push:
        raise SystemExit("continuous tick requires push")
    if batch_new:
        if (
            not 2 <= args.max_runs <= 10 or not args.push
            or args.skip_tests or args.skip_release_gate or args.new_only
            or args.include_rewrites or args.rewrite_release or continuous_tick
            or exact_run_ids is not None or fresh_ja_run_id is not None
            or fresh_ja_prepare or args.legacy_report or reconcile_push
            or args.pages_deploy or args.recover_exhausted_create_run
            or args.recover_exhausted_rewrite_run or args.recover_review_quarantine_run
        ):
            raise SystemExit("batch NEW requires --push, --max-runs 2..10 and full NEW release gates")
    elif (
        args.push and args.max_runs > 1 and exact_run_ids is None
        and fresh_ja_run_id is None and not continuous_tick
        and not args.rewrite_release
        and not args.deployment_preflight
        and not reconcile_push
    ):
        raise SystemExit("multi-run NEW push requires --batch-new")
    selector_kwargs = (
        {"exact_run_ids": exact_run_ids} if exact_run_ids is not None else {}
    )
    repo_root = args.repo_root.resolve()
    if args.legacy_report:
        print(json.dumps(legacy_serial_report(repo_root), ensure_ascii=False))
        return 0
    if args.queue_root is None:
        raise SystemExit("--queue-root is required unless --legacy-report is set")
    if sum((args.rewrite_release, args.include_rewrites, new_only)) > 1:
        raise SystemExit("publisher release modes cannot be combined")
    if fresh_ja_run_id is not None and (
        args.rewrite_release
        or args.include_rewrites
        or new_only
        or args.skip_tests
        or args.skip_release_gate
    ):
        raise SystemExit("exact fresh JA release only supports the publisher transaction contract")
    if fresh_ja_prepare and (args.dry_run or args.push):
        raise SystemExit("exact fresh JA prepare only registers a local queue run")
    create_recovery_run_ids = list(getattr(args, "recover_exhausted_create_run", []) or [])
    rewrite_recovery_run_ids = list(getattr(args, "recover_exhausted_rewrite_run", []) or [])
    review_quarantine_run_id = getattr(args, "recover_review_quarantine_run", None)
    if create_recovery_run_ids and rewrite_recovery_run_ids:
        raise SystemExit("create and rewrite retry recovery cannot be combined")
    if review_quarantine_run_id and (create_recovery_run_ids or rewrite_recovery_run_ids):
        raise SystemExit("review quarantine recovery cannot be combined with retry recovery")
    recovery_phase = "rewrite" if rewrite_recovery_run_ids else "create"
    recovery_run_ids = rewrite_recovery_run_ids or create_recovery_run_ids
    if recovery_run_ids and (
        args.rewrite_release
        or args.include_rewrites
        or new_only
        or args.legacy_report
    ):
        raise SystemExit("retry recovery cannot be combined with release modes")
    if review_quarantine_run_id and (
        args.rewrite_release
        or args.include_rewrites
        or new_only
        or args.legacy_report
    ):
        raise SystemExit("review quarantine recovery cannot be combined with release modes")
    if continuous_tick:
        publisher_fn = publish_continuous_tick
        if prefer_new_batch_size is not None:
            selector_kwargs["prefer_new_batch_size"] = prefer_new_batch_size
        selector_kwargs["alert_sender"] = capacity_guard._send_operator_alert_via_openclaw
        selector_kwargs["pages_enabled"] = bool(getattr(args, "pages_deploy", False))
    elif fresh_ja_run_id is not None:
        publisher_fn = None
    elif args.include_rewrites:
        publisher_fn = publish_ready_all
    elif args.rewrite_release:
        publisher_fn = publish_ready_rewrite_runs
    else:
        publisher_fn = publish_ready_runs
        if new_only:
            selector_kwargs["seed_translations"] = False
        if batch_new:
            selector_kwargs["batch_day"] = datetime.now(CONTINUOUS_TIMEZONE).date().isoformat()
    queue_root = args.queue_root.resolve()
    state_root = (repo_root / args.state_root).resolve() if not args.state_root.is_absolute() else args.state_root.resolve()
    runtime_receipt = _validate_formal_runtime(repo_root, queue_root, state_root)
    if batch_new and runtime_receipt.get("status") != "PASS":
        raise SystemExit("batch NEW requires formal runtime identity")
    if not reconcile_push and stopped is None:
        _trim_configured_launchd_logs()
    contract_values = (
        getattr(args, "expected_repo_root", None),
        getattr(args, "expected_queue_root", None),
        getattr(args, "expected_state_root", None),
        getattr(args, "expected_runtime_sha", None),
        getattr(args, "expected_runtime_digest", None),
        getattr(args, "expected_push_mode", None),
    )
    if (exact_run_ids is not None or fresh_ja_run_id is not None) and not all(
        value is not None for value in contract_values
    ):
        raise SystemExit("exact canary requires a complete deployment contract")
    if batch_new and not all(value is not None for value in contract_values):
        raise SystemExit("batch NEW requires a complete deployment contract")
    if continuous_tick and not all(value is not None for value in contract_values):
        raise SystemExit("continuous tick requires a complete deployment contract")
    if any(value is not None for value in contract_values) and not all(
        value is not None for value in contract_values
    ):
        raise SystemExit("deployment contract requires all expected values")
    if reconcile_push and not all(value is not None for value in contract_values):
        raise SystemExit("--reconcile-unresolved-push requires a complete deployment contract")
    if getattr(args, "deployment_preflight", False) and not all(
        value is not None for value in contract_values
    ):
        raise SystemExit("--deployment-preflight requires a complete deployment contract")
    manifest_authority_values = (
        getattr(args, "manifest_authorized_deployment_preflight", False),
        getattr(args, "runtime_manifest_authority", None),
        getattr(args, "expected_manifest_digest", None),
    )
    if any(bool(value) for value in manifest_authority_values) and not all(
        bool(value) for value in manifest_authority_values
    ):
        raise SystemExit("manifest-authorized preflight requires flag, path, and digest")
    if manifest_authority_values[0] and not getattr(args, "deployment_preflight", False):
        raise SystemExit("manifest authority is only valid for deployment preflight")
    manifest_authority = None
    if manifest_authority_values[0]:
        authority_path = manifest_authority_values[1]
        if (
            not authority_path.is_absolute()
            or authority_path.is_symlink()
            or not authority_path.is_file()
            or authority_path.resolve(strict=True) != authority_path
        ):
            raise SystemExit("runtime manifest authority path must be a canonical file")
        try:
            manifest_authority = formal_runtime.load_manifest(
                authority_path,
                str(manifest_authority_values[2]),
            )
        except formal_runtime.RuntimeManifestError as error:
            raise SystemExit(str(error)) from error
    # 正式 tick 已核對 manifest、actor 與 activation token，沿用同一權威收據。
    if manifest_authority is None and runtime_receipt.get("status") == "PASS":
        manifest_authority = runtime_receipt
    if all(value is not None for value in contract_values):
        if stopped is not None:
            run_git(repo_root, ["fetch", "origin", "main"], None)
        preflight = deployment_preflight(
            repo_root,
            queue_root,
            state_root,
            expected_repo_root=contract_values[0],
            expected_queue_root=contract_values[1],
            expected_state_root=contract_values[2],
            expected_runtime_sha=contract_values[3],
            expected_runtime_digest=contract_values[4],
            push=args.push,
            expected_push_mode=contract_values[5],
            max_runs=args.max_runs,
            expected_exact_run_ids=([fresh_ja_run_id] if fresh_ja_run_id is not None else exact_run_ids),
            manifest_authority=manifest_authority,
            expected_manifest_digest=(
                str(manifest_authority["manifest_digest"])
                if manifest_authority is not None
                else None
            ),
        )
        if stopped is not None:
            _check_stopped_exact_base(stopped, preflight["origin_main_sha"])
        if getattr(args, "deployment_preflight", False):
            print(json.dumps(preflight, ensure_ascii=False))
            return 0
    if reconcile_push:
        _validate_formal_runtime(repo_root, queue_root, state_root)
        result = _reconcile_unresolved_push(repo_root, state_root, run_git, queue_root=queue_root)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("status") in {"PUSH_OUTCOME_RECONCILED", "idle"} else 1
    resolve_locale_policy((getattr(args, "repo_root", None) or Path.cwd()).resolve())
    if getattr(args, "locale_policy", None) is not None:
        repo = args.repo_root.resolve()
        publisher_policy_path = args.locale_policy if args.locale_policy.is_absolute() else repo / args.locale_policy
        os.environ["PANTHEON_CONTENT_LOCALE_POLICY_FILE"] = str(publisher_policy_path)
        resolve_locale_policy(repo)


    if recovery_run_ids:
        if not args.dry_run and not all(
            value is not None for value in contract_values
        ):
            raise SystemExit(
                "retry recovery requires a complete deployment contract"
            )
        expected_retry_error = str(
            getattr(args, "expected_retry_error", "") or ""
        )
        recovery_reason = str(getattr(args, "recovery_reason", "") or "")
        if not expected_retry_error or not recovery_reason:
            raise SystemExit(
                "retry recovery requires --expected-retry-error "
                "and --recovery-reason"
            )
        expected_recovery_digest = getattr(
            args,
            "expected_recovery_digest",
            None,
        )
        if not args.dry_run and not expected_recovery_digest:
            raise SystemExit(
                "retry recovery requires --expected-recovery-digest "
                "from a current dry-run"
            )
        result = recover_exhausted_create_retries(
            repo_root,
            queue_root,
            state_root,
            run_ids=recovery_run_ids,
            expected_error=expected_retry_error,
            reason=recovery_reason,
            expected_recovery_digest=expected_recovery_digest,
            dry_run=args.dry_run,
            phase=recovery_phase,
            expected_quarantine_reason=getattr(args, "expected_quarantine_reason", None),
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if review_quarantine_run_id:
        if not args.dry_run and not all(
            value is not None for value in contract_values
        ):
            raise SystemExit(
                "review quarantine recovery requires a complete deployment contract"
            )
        expected_quarantine_reason = str(
            getattr(args, "expected_quarantine_reason", "") or ""
        )
        recovery_reason = str(getattr(args, "recovery_reason", "") or "")
        if not expected_quarantine_reason or not recovery_reason:
            raise SystemExit(
                "review quarantine recovery requires --expected-quarantine-reason "
                "and --recovery-reason"
            )
        expected_recovery_digest = getattr(
            args,
            "expected_recovery_digest",
            None,
        )
        if not args.dry_run and not expected_recovery_digest:
            raise SystemExit(
                "review quarantine recovery requires --expected-recovery-digest "
                "from a current dry-run"
            )
        result = recover_create_review_quarantine(
            repo_root,
            queue_root,
            state_root,
            run_id=str(review_quarantine_run_id),
            expected_quarantine_reason=expected_quarantine_reason,
            reason=recovery_reason,
            expected_recovery_digest=expected_recovery_digest,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    state_root.mkdir(parents=True, exist_ok=True)
    if fresh_ja_prepare:
        result = prepare_exact_fresh_ja_translation_run(
            repo_root,
            queue_root,
            state_root,
            str(getattr(args, "prepare_exact_fresh_ja_source_run_id")),
            str(getattr(args, "prepare_exact_fresh_ja_article_id")),
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not args.dry_run:
        _validate_formal_runtime(repo_root, queue_root, state_root)
    if continuous_tick:
        stopped = _continuous_preexisting_stop(state_root, selector_kwargs.get("alert_sender"))
        if stopped is not None:
            print(json.dumps(stopped, ensure_ascii=False))
            return 1
    with _transaction_worktree_or_busy(repo_root, state_root) as transaction_root:
        if transaction_root is None:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "status": "busy"}))
            return 0
        if fresh_ja_run_id is not None:
            result = publish_exact_fresh_ja_translation_run(
                transaction_root,
                queue_root,
                state_root,
                fresh_ja_run_id,
                dry_run=args.dry_run,
                push=args.push,
            )
        else:
            result = publisher_fn(
                transaction_root,
                queue_root,
                state_root,
                max_runs=args.max_runs,
                dry_run=args.dry_run,
                push=args.push,
                run_tests=not args.skip_tests,
                release_gate=not args.skip_release_gate,
                **selector_kwargs,
            )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") in {*SUCCESS_STATUSES, "ok"} else 1


def _check_stopped_publisher_source(actor: Path) -> None:
    """執行端不可由其他 checkout 匯入准入或發布程式。"""
    for module_path in (__file__, formal_runtime.__file__, capacity_guard.__file__,
                        capacity_guard.runtime_activation.__file__):
        if Path(module_path).resolve() != actor / "scripts" / Path(module_path).name:
            raise PublishBlocked("停止交接的載入程式與指定 actor 不符")


_ordinary_publisher_cli = formal_runtime.with_runtime_work_lease(_run_publisher_cli)


@functools.wraps(_run_publisher_cli)
def main() -> int:
    args = parse_args()
    proof = getattr(args, "all_stop_receipt", None)
    digest = getattr(args, "all_stop_sha256", None)
    if proof is None and digest is None:
        return _ordinary_publisher_cli(args)

    ids = _normalize_exact_run_ids(args.exact_run_id)
    if not ids or len(ids) != 1 or args.max_runs != 1 or not args.push:
        raise SystemExit("停止交接只接受單一 exact run、max-runs 1 與 push")
    # 只接受既有單篇 create 交易及完整 expected 契約，其他操作維持原停線。
    allowed = {"repo_root", "queue_root", "state_root", "all_stop_receipt", "all_stop_sha256",
               "exact_run_id", "max_runs", "push", "expected_repo_root", "expected_queue_root",
               "expected_state_root", "expected_runtime_sha", "expected_runtime_digest", "expected_push_mode"}
    if any(value for key, value in vars(args).items() if key not in allowed):
        raise SystemExit("停止交接不支援其他模式、selector 或省略交易 gate")
    if not all(getattr(args, key, None) for key in allowed) or args.expected_push_mode != "push":
        raise SystemExit("停止交接需要完整 expected 契約與收據摘要")
    actor = args.repo_root.resolve(strict=True)
    queue = args.queue_root.resolve(strict=True)
    state = (actor / args.state_root).resolve(strict=True)
    run_id, = ids
    binding = _StoppedExactPublication(actor, queue, state, run_id, args.expected_runtime_sha,
                                       args.expected_runtime_digest, proof, digest)
    with formal_runtime.stopped_exact_publish_lease(queue, state, run_id, proof, digest):
        _check_stopped_publisher_source(actor)
        token = _STOPPED_EXACT.set(binding)
        try:
            return _run_publisher_cli(args)
        finally:
            _STOPPED_EXACT.reset(token)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except formal_runtime.RuntimeWorkBusy:
        # 與原生 wrapper 的停線退出碼一致；其餘錯誤維持失敗。
        raise SystemExit(os.EX_TEMPFAIL)
